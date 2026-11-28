"""Issue #117: build-only tooling must never reach the W02 frozen bundle."""
from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from scripts import w02_freezer as freezer

ROOT = Path(__file__).resolve().parents[1]


class FreezerLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_committed_build_lock_partitions_into_freezer_and_build_only(self):
        pins = freezer.freezer_pins(ROOT / "requirements-w02-build.lock")
        self.assertEqual({name for name, _ in pins}, freezer.FREEZER)
        rendered = freezer.render_freezer_lock(pins)
        out = self.root / "freezer.lock"
        out.write_text(rendered, encoding="utf-8")
        versions = freezer.lock_versions(out)
        self.assertEqual(set(versions), freezer.FREEZER)
        for name in freezer.BUILD_ONLY:
            self.assertNotIn(name + "==", rendered)
        self.assertEqual(rendered.count("--hash=sha256:"), len(freezer.FREEZER))

    def test_build_lock_drift_is_refused(self):
        lock = self.root / "build.lock"
        lock.write_text((ROOT / "requirements-w02-build.lock").read_text(encoding="utf-8")
                        + "newtool==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n",
                        encoding="utf-8")
        with self.assertRaisesRegex(freezer.FreezerError, "unexpected=newtool"):
            freezer.freezer_pins(lock)

    def test_runtime_and_build_locks_do_not_overlap(self):
        runtime = freezer.lock_versions(ROOT / "requirements-w02-runtime.lock")
        self.assertFalse(set(runtime) & (freezer.FREEZER | freezer.BUILD_ONLY))


class FreezeEnvironmentTests(unittest.TestCase):
    RUNTIME = {"nicegui": "3.18.0"}
    FREEZER = {"pyinstaller": "6.16.0"}

    def test_exact_environment_passes(self):
        freezer.check_environment(
            {"nicegui": "3.18.0", "pyinstaller": "6.16.0", "pip": "25.0"},
            self.RUNTIME, self.FREEZER)

    def test_build_only_distribution_is_refused(self):
        with self.assertRaisesRegex(freezer.FreezerError, "build-only.*cryptography"):
            freezer.check_environment(
                {"nicegui": "3.18.0", "pyinstaller": "6.16.0", "cryptography": "46.0.2"},
                self.RUNTIME, self.FREEZER)

    def test_unlocked_distribution_is_refused(self):
        with self.assertRaisesRegex(freezer.FreezerError, "outside.*stray"):
            freezer.check_environment(
                {"nicegui": "3.18.0", "pyinstaller": "6.16.0", "stray": "1"},
                self.RUNTIME, self.FREEZER)

    def test_version_drift_and_missing_are_refused(self):
        with self.assertRaisesRegex(freezer.FreezerError, "differs"):
            freezer.check_environment({"nicegui": "3.17.0", "pyinstaller": "6.16.0"},
                                      self.RUNTIME, self.FREEZER)
        with self.assertRaisesRegex(freezer.FreezerError, "not installed"):
            freezer.check_environment({"nicegui": "3.18.0"}, self.RUNTIME, self.FREEZER)


class FrozenBundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bundle = Path(self.tmp.name) / "ClimateChamberServer"
        (self.bundle / "_internal/nicegui").mkdir(parents=True)

    def test_clean_bundle_passes(self):
        freezer.check_bundle(self.bundle)

    def test_bundle_with_build_only_package_is_refused(self):
        for relative in ("_internal/cryptography/__init__.py",
                         "_internal/_cffi_backend.cp312-win_amd64.pyd",
                         "_internal/cryptography-46.0.2.dist-info/METADATA"):
            with self.subTest(relative=relative):
                path = self.bundle / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
                with self.assertRaisesRegex(freezer.FreezerError, "build-only"):
                    freezer.check_bundle(self.bundle)
                top = self.bundle / Path(relative).parts[0] / Path(relative).parts[1]
                if top.is_dir():
                    shutil.rmtree(top)
                else:
                    top.unlink()
                freezer.check_bundle(self.bundle)

    def test_missing_bundle_is_refused(self):
        with self.assertRaisesRegex(freezer.FreezerError, "missing"):
            freezer.check_bundle(self.bundle / "absent")


if __name__ == "__main__":
    unittest.main()
