"""Check-only plugin update discovery for the Plugins page.

Compares the running plugins with a published index (``plugins/index.json``)
and reports the vendor driver's installed, pinned and upstream commits.
Nothing is downloaded or installed here: updating requires the signed upload
and compatibility test of PLUGINS_TAB_PLAN Phase 3, and a hardware change still
needs H01 requalification.

The request carries no user, chamber or site data; it is a plain HTTPS GET
with a generic user agent, a short timeout and a size cap.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

UPDATE_INDEX_ENV = "CHAMBER_PLUGIN_UPDATE_INDEX"
DEFAULT_INDEX_URL = ("https://raw.githubusercontent.com/ami3go/"
                     "VotschTechnik-climate-chamber-GUI/main/plugins/index.json")
DRIVER_UPSTREAM_URL = ("https://api.github.com/repos/ami3go/"
                       "VotschTechnik-climate-chamber-Python/commits/main")
DRIVER_DISTRIBUTION = "VotschTechnikClimateChamber"
HARDWARE_REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements-hardware.txt"
TIMEOUT_S = 5.0
MAX_BYTES = 64 * 1024
_USER_AGENT = "chamber-gui-update-check"
_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_VERSION = re.compile(r"^\d+(\.\d+){0,3}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class UpdateCheckError(RuntimeError):
    pass


@dataclass(frozen=True)
class PluginUpdate:
    key: str
    kind: str
    current: str
    latest: str
    state: str      # "update available" | "up to date" | "newer than index"
                    # | "not in index" | "version unknown"
    notes: str = ""


@dataclass(frozen=True)
class DriverStatus:
    name: str
    installed: str
    pinned: str
    upstream: str
    state: str


@dataclass(frozen=True)
class UpdateReport:
    checked_at_utc: str
    source: str
    plugins: tuple[PluginUpdate, ...]
    driver: DriverStatus | None
    errors: tuple[str, ...] = ()

    @property
    def updates_available(self) -> int:
        return sum(p.state == "update available" for p in self.plugins)


def update_source() -> str | None:
    """Configured index location; None when checking is switched off."""
    raw = os.environ.get(UPDATE_INDEX_ENV, "").strip()
    if raw.lower() in {"off", "none", "0", "disabled"}:
        return None
    return raw or DEFAULT_INDEX_URL


def _fetch_https(url: str) -> bytes:
    if not url.startswith("https://"):
        raise UpdateCheckError("Only https:// update sources are allowed")
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT,
                                                   "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise UpdateCheckError(f"{url} answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        reason = getattr(exc, "reason", exc)
        raise UpdateCheckError(f"Could not reach {url}: {reason}") from exc
    if len(data) > MAX_BYTES:
        raise UpdateCheckError("Update source response is too large")
    return data


def _read_source(source: str, fetch: Callable[[str], bytes]) -> bytes:
    if "://" in source:
        return fetch(source)
    path = Path(source)
    if not path.is_file():
        raise UpdateCheckError(f"Update index file not found: {source}")
    if path.stat().st_size > MAX_BYTES:
        raise UpdateCheckError("Update index file is too large")
    return path.read_bytes()


def parse_index(raw: bytes) -> dict[str, dict[str, str]]:
    """Strictly validated ``{key: {kind, package, version, notes}}``."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateCheckError("Update index is not valid JSON") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise UpdateCheckError("Update index has an unsupported schema")
    plugins = data.get("plugins")
    if not isinstance(plugins, dict) or len(plugins) > 100:
        raise UpdateCheckError("Update index has no plugin list")
    result = {}
    for key, entry in plugins.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key) or not isinstance(entry, dict):
            raise UpdateCheckError("Update index has a malformed entry")
        version = entry.get("version")
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise UpdateCheckError(f"Update index entry {key!r} has no valid version")
        result[key] = {name: str(entry.get(name, ""))[:200]
                       for name in ("kind", "package", "notes")} | {"version": version}
    return result


def compare_versions(current: str, latest: str) -> int | None:
    """-1/0/1 for plain dotted numeric versions; None if either is not one."""
    if not (_VERSION.fullmatch(current or "") and _VERSION.fullmatch(latest or "")):
        return None
    a = [int(part) for part in current.split(".")]
    b = [int(part) for part in latest.split(".")]
    width = max(len(a), len(b))
    a += [0] * (width - len(a))
    b += [0] * (width - len(b))
    return (a > b) - (a < b)


def pinned_driver_commit(requirements: Path = HARDWARE_REQUIREMENTS) -> str:
    try:
        text = requirements.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in text.splitlines():
        if line.strip().startswith(DRIVER_DISTRIBUTION):
            match = re.search(r"@([0-9a-f]{40})\b", line)
            if match:
                return match.group(1)
    return ""


def upstream_driver_commit(fetch: Callable[[str], bytes]) -> str:
    try:
        data = json.loads(fetch(DRIVER_UPSTREAM_URL).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateCheckError("Upstream driver answer is not valid JSON") from exc
    sha = data.get("sha") if isinstance(data, dict) else None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise UpdateCheckError("Upstream driver answer has no commit")
    return sha


def _driver_state(installed: str, pinned: str, upstream: str) -> str:
    if not installed:
        return "driver not installed"
    if pinned and installed != pinned:
        return "installed commit differs from the reviewed pin — reinstall requirements"
    if upstream and pinned and upstream != pinned:
        return "newer upstream commits exist — not reviewed for this GUI"
    if upstream and pinned:
        return "up to date with the reviewed pin"
    return "installed"


def check_updates(running: Iterable[tuple[str, str, str]], *, source: str | None,
                  fetch: Callable[[str], bytes] = _fetch_https,
                  driver_installed: str = "", check_driver: bool = True,
                  requirements: Path = HARDWARE_REQUIREMENTS) -> UpdateReport:
    """``running`` is ``(key, kind, version)`` for every loaded plugin."""
    errors: list[str] = []
    index: dict[str, dict[str, str]] = {}
    if source is None:
        errors.append(f"Update checking is switched off ({UPDATE_INDEX_ENV}=off)")
    else:
        try:
            index = parse_index(_read_source(source, fetch))
        except UpdateCheckError as exc:
            errors.append(str(exc))
    plugins = []
    for key, kind, version in running:
        entry = index.get(key)
        if entry is None:
            plugins.append(PluginUpdate(key, kind, version, "", "not in index"))
            continue
        order = compare_versions(version, entry["version"])
        state = ("version unknown" if order is None else "update available" if order < 0
                 else "up to date" if order == 0 else "newer than index")
        plugins.append(PluginUpdate(key, kind, version, entry["version"], state,
                                    entry["notes"]))
    driver = None
    if check_driver:
        pinned = pinned_driver_commit(requirements)
        upstream = ""
        if source is not None and "://" in source:
            try:
                upstream = upstream_driver_commit(fetch)
            except UpdateCheckError as exc:
                errors.append(f"Driver: {exc}")
        driver = DriverStatus(DRIVER_DISTRIBUTION, driver_installed, pinned, upstream,
                              _driver_state(driver_installed, pinned, upstream))
    return UpdateReport(datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        source or "off", tuple(plugins), driver, tuple(errors))
