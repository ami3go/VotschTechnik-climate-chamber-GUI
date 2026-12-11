"""Private credential directories on Windows (exercised on any OS with a fake icacls).

The SDDL fixtures are the real values read on Windows 11 build 26100:
a new folder under C:\\ inherits Authenticated Users and Users; after the
helper's icacls call only SYSTEM, Administrators and the user remain.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chamber_web.security import private_dir
from chamber_web.security.private_dir import (
    broad_trustees, ensure_private_directory, read_sddl, restrict_to_current_user,
)

USER_SID = "S-1-5-21-1077414310-1687101331-2164992775-1000"
INHERITED_SDDL = ("D:AI(A;OICIID;FA;;;BA)(A;OICIID;FA;;;SY)(A;OICIID;0x1200a9;;;BU)"
                  "(A;ID;0x1301bf;;;AU)(A;OICIIOID;SDGXGWGR;;;AU)")
PRIVATE_SDDL = ("D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
                f"(A;OICI;FA;;;{USER_SID})")


class FakeWindows:
    """Stands in for subprocess.run of whoami and icacls; records every call."""

    def __init__(self, *, sddl=INHERITED_SDDL, whoami_ok=True, icacls_exit=0):
        self.sddl, self.whoami_ok, self.icacls_exit = sddl, whoami_ok, icacls_exit
        self.calls: list[list[str]] = []

    def __call__(self, arguments):
        self.calls.append(list(arguments))
        # On Windows the helper passes the System32 path; match on the tool name.
        if Path(arguments[0]).stem.lower() == "whoami":
            if not self.whoami_ok:
                return subprocess.CompletedProcess(arguments, 1, b"", b"")
            return subprocess.CompletedProcess(
                arguments, 0, f'"host\\user","{USER_SID}"\r\n'.encode("ascii"), b"")
        if "/save" in arguments:
            target = Path(arguments[arguments.index("/save") + 1])
            target.write_bytes(f"{arguments[1]}\r\n{self.sddl}\r\n\r\n".encode("utf-16-le"))
            return subprocess.CompletedProcess(arguments, 0, b"", b"")
        return subprocess.CompletedProcess(arguments, self.icacls_exit, b"", b"")

    def grants(self):
        return [c for c in self.calls if "/grant:r" in c]

    @staticmethod
    def tool(call):
        return Path(call[0]).stem.lower()


class SddlTests(unittest.TestCase):
    def test_inherited_c_drive_folder_is_broad(self):
        self.assertEqual(broad_trustees(INHERITED_SDDL), ["AU", "BU"])

    def test_private_acl_is_not_broad(self):
        self.assertEqual(broad_trustees(PRIVATE_SDDL), [])

    def test_owner_group_prefix_sacl_and_deny_entries(self):
        sddl = ("O:BAG:S-1-5-21-1-2-3-513D:PAI(D;;FA;;;WD)(A;OICI;FA;;;SY)(A;;FR;;;WD)"
                "S:(AU;SA;FA;;;AU)")
        self.assertEqual(broad_trustees(sddl), ["WD"])  # allow only; the SACL is ignored
        self.assertEqual(broad_trustees("O:BA"), [])  # no DACL at all

    def test_well_known_sids_are_recognised(self):
        self.assertEqual(broad_trustees("D:(A;;FA;;;S-1-1-0)(A;;FA;;;S-1-5-32-545)"),
                         ["S-1-1-0", "S-1-5-32-545"])

    def test_read_sddl_decodes_the_utf16_file_icacls_writes(self):
        fake = FakeWindows()
        with patch.object(private_dir, "_run", fake):
            self.assertEqual(read_sddl(Path("C:/anything")), INHERITED_SDDL)


class SystemToolPathTests(unittest.TestCase):
    def test_tools_are_taken_from_system32_so_a_planted_exe_in_the_cwd_is_not_run(self):
        with tempfile.TemporaryDirectory() as root:
            system32 = Path(root) / "System32"
            system32.mkdir()
            (system32 / "icacls.exe").write_bytes(b"")
            with patch.dict("os.environ", {"SystemRoot": root}):
                self.assertEqual(private_dir._tool("icacls"), str(system32 / "icacls.exe"))
                # a tool that is not there keeps its bare name (only reachable off Windows)
                self.assertEqual(private_dir._tool("whoami"), "whoami")


class EnsurePrivateDirectoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        private_dir._warned.clear()

    def windows(self, fake):
        stack = [patch.object(private_dir, "_is_windows", return_value=True),
                 patch.object(private_dir, "_run", fake)]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

    def test_new_directory_is_restricted_at_the_topmost_created_folder_only(self):
        fake = FakeWindows()
        self.windows(fake)
        target = self.root / "chamber" / "security"
        ensure_private_directory(target)
        self.assertTrue(target.is_dir())
        (call,) = fake.grants()
        self.assertEqual([fake.tool(call), call[1], call[2]],
                         ["icacls", str(self.root / "chamber"), "/inheritance:r"])
        self.assertEqual(sorted(call[4:]), sorted([
            "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F", f"*{USER_SID}:(OI)(CI)F"]))
        self.assertNotIn(str(self.root), [c[1] for c in fake.grants()])  # pre-existing parent untouched

    def test_existing_directory_is_never_modified_but_warned_about_once(self):
        fake = FakeWindows(sddl=INHERITED_SDDL)
        self.windows(fake)
        existing = self.root / "security"
        existing.mkdir()
        with patch.object(private_dir, "_warn") as warn:
            ensure_private_directory(existing)
            ensure_private_directory(existing)
        self.assertEqual(fake.grants(), [])
        warn.assert_called_once()
        self.assertIn("AU, BU", warn.call_args.args[0])

    def test_existing_private_directory_gives_no_warning(self):
        self.windows(FakeWindows(sddl=PRIVATE_SDDL))
        existing = self.root / "security"
        existing.mkdir()
        with patch.object(private_dir, "_warn") as warn:
            ensure_private_directory(existing)
        warn.assert_not_called()

    def test_never_removes_inherited_access_without_the_users_own_sid(self):
        """An elevated process owns new folders as Administrators; without an
        explicit grant to the user a later non-elevated run would be locked out."""
        fake = FakeWindows(whoami_ok=False)
        self.windows(fake)
        with patch.object(private_dir, "_warn") as warn:
            ensure_private_directory(self.root / "security")
        self.assertTrue((self.root / "security").is_dir())  # startup is not blocked
        self.assertEqual(fake.grants(), [])
        self.assertIn("Could not identify the current user", warn.call_args.args[0])

    def test_icacls_failure_warns_and_does_not_raise(self):
        self.windows(FakeWindows(icacls_exit=5))
        with patch.object(private_dir, "_warn") as warn:
            ensure_private_directory(self.root / "security")
        self.assertTrue((self.root / "security").is_dir())
        self.assertIn("exit 5", warn.call_args.args[0])

    def test_missing_icacls_warns_and_does_not_raise(self):
        def broken(_arguments):
            raise FileNotFoundError("icacls")
        self.windows(broken)
        with patch.object(private_dir, "_warn"):
            ensure_private_directory(self.root / "security")
        self.assertTrue((self.root / "security").is_dir())

    def test_posix_makes_no_subprocess_call(self):
        # Force the non-Windows branch: on a real Windows runner the helper
        # correctly calls whoami/icacls.
        with patch.object(private_dir, "_is_windows", return_value=False), \
             patch.object(private_dir, "_run") as run:
            ensure_private_directory(self.root / "a" / "b")
            self.assertEqual(restrict_to_current_user(self.root), False)
        run.assert_not_called()

    def test_security_store_creates_its_directory_through_the_helper(self):
        from chamber_web.security.auth import SecurityStore
        fake = FakeWindows()
        self.windows(fake)
        SecurityStore(self.root / "newhome" / "security")
        (call,) = fake.grants()
        self.assertEqual(call[1], str(self.root / "newhome"))


if __name__ == "__main__":
    unittest.main()
