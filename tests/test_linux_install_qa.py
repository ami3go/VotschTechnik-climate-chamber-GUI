"""scripts/linux_install_qa.sh: syntax and interface (the install itself runs in a clean container)."""
from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "linux_install_qa.sh"


# Linux-only script; on Windows runners `bash` is the WSL stub, not a shell.
@unittest.skipIf(os.name == "nt", "Linux-only script")
@unittest.skipUnless(shutil.which("bash"), "bash is required")
class LinuxInstallQaTests(unittest.TestCase):
    def test_script_parses(self):
        result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unknown_option_is_refused_before_anything_is_installed(self):
        result = subprocess.run(["bash", str(SCRIPT), "--no-such-option"], capture_output=True,
                                text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown option", result.stderr)


if __name__ == "__main__":
    unittest.main()
