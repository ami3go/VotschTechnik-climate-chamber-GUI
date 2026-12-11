"""Private directories for credentials on Windows.

On POSIX the server keeps credential directories private with ``chmod 0o700``.
On Windows ``os.chmod`` cannot set permissions, so a directory simply inherits
its parent's access list. Under a default user profile that is private, but a
custom ``CHAMBER_SECURITY_DIR`` under for example ``C:\\data`` inherits
"Authenticated Users: modify", so every signed-in user could read the password
database and the signing keys.

Policy (deliberately conservative, no surprise changes to existing data):

- A directory this process **creates** is made private: inheritance is removed
  and only the current user, SYSTEM and Administrators get access. The current
  user is granted explicitly by SID, because an elevated process creates
  objects owned by ``BUILTIN\\Administrators`` and a later non-elevated run of
  the same user would otherwise be locked out. Nothing is changed unless that
  SID is known.
- A directory that **already exists** is never modified. If it is accessible to
  a broad group (Everyone, Authenticated Users, Users, ...), a warning is
  printed once so the operator can fix it.

All of this is best effort and never stops the server from starting.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

LOGGER = logging.getLogger("chamber_web.security")

# SDDL trustees that mean "many people": Everyone, Authenticated Users, Users,
# Interactive, Network, Anonymous (aliases and their well-known SIDs).
BROAD_TRUSTEES = frozenset({
    "WD", "AU", "BU", "IU", "NU", "AN",
    "S-1-1-0", "S-1-5-11", "S-1-5-32-545", "S-1-5-4", "S-1-5-2", "S-1-5-7",
})
_SYSTEM_SID = "S-1-5-18"
_ADMINISTRATORS_SID = "S-1-5-32-544"
_TIMEOUT_S = 30
_warned: set[str] = set()


def _is_windows() -> bool:
    return os.name == "nt"


def _warn(message: str) -> None:
    LOGGER.warning(message)
    print("WARNING: " + message, file=sys.stderr, flush=True)


def broad_trustees(sddl: str) -> list[str]:
    """Broad trustees that are *allowed* access in an SDDL string's DACL."""
    marker = sddl.find("D:")
    if marker < 0:
        return []
    dacl = sddl[marker + 2:]
    end = dacl.find("S:")  # a SACL may follow the DACL
    if end >= 0:
        dacl = dacl[:end]
    found = set()
    for ace in re.findall(r"\(([^()]*)\)", dacl):
        fields = ace.split(";")
        if len(fields) >= 6 and fields[0] in ("A", "OA") and fields[5] in BROAD_TRUSTEES:
            found.add(fields[5])
    return sorted(found)


def _tool(name: str) -> str:
    """Path of a Windows system tool (``icacls``, ``whoami``) in System32.

    A bare executable name is also searched for in the current directory by
    CreateProcess, so a planted ``icacls.exe`` there would run with the
    server's rights. Falls back to the bare name only when System32 has no such
    file (non-Windows tests).
    """
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
    candidate = Path(root) / "System32" / f"{name}.exe"
    return str(candidate) if candidate.is_file() else name


def _run(arguments: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(arguments, capture_output=True, timeout=_TIMEOUT_S, check=False)


def current_user_sid() -> str | None:
    """SID of the account this process runs as (the same for elevated and not)."""
    try:
        result = _run([_tool("whoami"), "/user", "/fo", "csv", "/nh"])
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    match = re.search(r'"(S-1-[0-9-]+)"', result.stdout.decode("ascii", "ignore"))
    return match.group(1) if match else None


def read_sddl(path: Path) -> str | None:
    """The directory's security descriptor as SDDL (locale independent), or None."""
    with tempfile.TemporaryDirectory() as scratch:
        saved = Path(scratch) / "acl.txt"
        try:
            result = _run([_tool("icacls"), str(path), "/save", str(saved), "/c"])
            if result.returncode != 0 or not saved.is_file():
                return None
            raw = saved.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return None
    # icacls writes UTF-16; fall back to the ANSI code page if it ever does not.
    text = raw.decode("utf-16-le" if b"\x00" in raw[:8] else "utf-8", "ignore")
    match = re.search(r"^[ODG]:\S*", text, re.MULTILINE)
    return match.group(0).strip() if match else None


def restrict_to_current_user(path: Path) -> bool:
    """Make ``path`` private (user, SYSTEM, Administrators). True when applied."""
    if not _is_windows():
        return False
    sid = current_user_sid()
    if sid is None:
        _warn(f"Could not identify the current user; left {path} with inherited "
              "access. Restrict it to the server account manually.")
        return False
    grants = [f"*{_SYSTEM_SID}:(OI)(CI)F", f"*{_ADMINISTRATORS_SID}:(OI)(CI)F",
              f"*{sid}:(OI)(CI)F"]
    try:
        result = _run([_tool("icacls"), str(path), "/inheritance:r", "/grant:r", *grants])
    except (OSError, subprocess.SubprocessError) as exc:
        _warn(f"Could not restrict access to {path} ({type(exc).__name__}); "
              "restrict it to the server account manually.")
        return False
    if result.returncode != 0:
        _warn(f"icacls could not restrict access to {path} (exit {result.returncode}); "
              "restrict it to the server account manually.")
        return False
    return True


def warn_if_broadly_accessible(path: Path) -> list[str]:
    """Warn once per path when a broad group can access an existing directory."""
    if not _is_windows():
        return []
    sddl = read_sddl(path)
    broad = broad_trustees(sddl) if sddl else []
    key = os.path.normcase(str(path))
    if broad and key not in _warned:
        _warned.add(key)
        _warn(f"{path} holds credentials but is accessible to {', '.join(broad)} "
              "(inherited from its parent folder). Move it under the server "
              "account's profile, or remove those groups from the folder's "
              "permissions (keep the server account, SYSTEM and Administrators).")
    return broad


def _topmost_missing(path: Path) -> Path | None:
    missing = None
    candidate = path
    while not candidate.exists():
        missing = candidate
        if candidate.parent == candidate:
            break
        candidate = candidate.parent
    return missing


def ensure_private_directory(path: Path | str) -> Path:
    """Create ``path`` (and parents). On Windows a directory we create becomes
    private; one that already exists is only checked and warned about."""
    path = Path(path)
    created = _topmost_missing(path)
    path.mkdir(parents=True, exist_ok=True)
    if _is_windows():
        if created is not None:
            restrict_to_current_user(created)
        else:
            warn_if_broadly_accessible(path)
    return path
