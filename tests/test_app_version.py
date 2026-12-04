"""Release metadata: one application version, matched by CHANGELOG and CLI."""
from __future__ import annotations

import argparse
import contextlib
import io
import re
import unittest
from pathlib import Path

import chamber_web
from chamber_web import maintenance

ROOT = Path(__file__).resolve().parents[1]
# PEP 440 public version subset used by this project: X.Y.Z with optional aN/bN/rcN.
PEP440 = re.compile(r"^\d+\.\d+\.\d+((a|b|rc)\d+)?$")


class AppVersionTests(unittest.TestCase):
    def test_version_is_pep440(self):
        self.assertRegex(chamber_web.__version__, PEP440)

    def test_changelog_has_an_entry_for_the_current_version(self):
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## [Unreleased]", changelog)
        self.assertIn(f"## [{chamber_web.__version__}]", changelog)

    def test_server_cli_reports_the_version(self):
        parser = argparse.ArgumentParser()
        maintenance.add_arguments(parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_:
            parser.parse_args(["--version"])
        self.assertEqual(exit_.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"Climate Chamber {chamber_web.__version__}")


if __name__ == "__main__":
    unittest.main()
