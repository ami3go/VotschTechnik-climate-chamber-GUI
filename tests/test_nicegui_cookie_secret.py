"""G08 cookie-key filesystem trust boundary (offline; no network or hardware)."""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from chamber_web.security import nicegui as web_security


class CookieSecretFileTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "security"
        self.path = self.directory / "nicegui_cookie_secret"
        override = patch.object(
            web_security, "security_directory", return_value=self.directory)
        override.start()
        self.addCleanup(override.stop)

    def test_secret_is_generated_once_and_persisted(self):
        first = web_security.cookie_secret()
        second = web_security.cookie_secret()
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        self.assertEqual(self.path.read_text(encoding="ascii"), first)
        if os.name != "nt":
            self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_existing_symlink_key_is_refused(self):
        self.directory.mkdir()
        target = Path(self.directory.parent) / "external_key"
        target.write_text("a" * 64, encoding="ascii")
        if os.name != "nt":
            target.chmod(0o600)
        try:
            self.path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink unavailable on this runner")
        with self.assertRaisesRegex(RuntimeError, "Symlink"):
            web_security.cookie_secret()

    def test_non_regular_key_is_refused(self):
        self.directory.mkdir()
        self.path.mkdir()
        with self.assertRaisesRegex(RuntimeError, "Nonregular"):
            web_security.cookie_secret()

    def test_oversized_existing_key_is_refused(self):
        self.directory.mkdir()
        self.path.write_text("a" * 256, encoding="ascii")
        if os.name != "nt":
            self.path.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "Invalid persistent"):
            web_security.cookie_secret()

    def _write_key(self, content: str) -> None:
        self.directory.mkdir(exist_ok=True)
        with self.path.open("w", encoding="ascii", newline="") as output:
            output.write(content)
        if os.name != "nt":
            self.path.chmod(0o600)

    def test_trailing_content_after_valid_key_is_refused(self):
        # Previously read(66) accepted '<64 hex>\n\n<anything>'.
        for suffix in ("\n\nX", "\n\n" + "c" * 64, "\n" + " " * 20 + "X"):
            with self.subTest(suffix=suffix):
                self._write_key("a" * 64 + suffix)
                with self.assertRaisesRegex(RuntimeError, "Invalid persistent"):
                    web_security.cookie_secret()

    def test_key_with_trailing_newline_or_crlf_is_accepted(self):
        for suffix in ("\n", "\r\n"):
            with self.subTest(suffix=suffix):
                self._write_key("d" * 64 + suffix)
                self.assertEqual(web_security.cookie_secret(), "d" * 64)

    @unittest.skipIf(os.name == "nt", "POSIX named-pipe filesystem test")
    def test_named_pipe_is_refused_without_waiting_for_writer(self):
        self.directory.mkdir()
        os.mkfifo(self.path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "Nonregular"):
            web_security.cookie_secret()

    def test_existing_key_is_read_without_path_read_text(self):
        self.directory.mkdir()
        self.path.write_text("b" * 64, encoding="ascii")
        if os.name != "nt":
            self.path.chmod(0o600)
        with patch.object(Path, "read_text", side_effect=AssertionError("unsafe read")):
            self.assertEqual(web_security.cookie_secret(), "b" * 64)

    @unittest.skipIf(os.name == "nt", "POSIX ownership and mode validation")
    def test_insecure_permissions_are_refused(self):
        self.directory.mkdir(mode=0o700)
        self.path.write_text("a" * 64, encoding="ascii")
        self.path.chmod(0o644)
        with self.assertRaisesRegex(PermissionError, "permissions"):
            web_security.cookie_secret()

    @unittest.skipIf(os.name == "nt", "POSIX ownership and mode validation")
    def test_foreign_owner_is_refused(self):
        self.directory.mkdir(mode=0o700)
        self.path.write_text("a" * 64, encoding="ascii")
        self.path.chmod(0o600)
        with patch.object(web_security.os, "getuid", return_value=-1), \
                self.assertRaisesRegex(PermissionError, "ownership"):
            web_security.cookie_secret()


if __name__ == "__main__":
    unittest.main()
