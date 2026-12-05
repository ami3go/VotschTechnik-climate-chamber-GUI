"""Data written by the previous version opens unchanged in this version.

The fixture under tests/fixtures/upgrade/d658332/ was generated with the
code of main d658332 (before the 2026-12-04/05 release work) by
tests/fixtures/upgrade/generate_upgrade_fixture.py. It is copied to a
temporary directory first, because opening the stores may migrate files.
To add a fixture for a newer released version, run the generator inside
that version's checkout and add a directory named after its commit.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from chamber_web.composition.chamber_registry import ChamberRegistry
from chamber_web.persistence.data_backup import (
    backup_application_data, verify_application_backup,
)
from chamber_web.persistence.profile_folders import ProfileFolderStore
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.persistence.runs import RunStore
from chamber_web.security.auth import Role, SecurityStore
from chamber_web.security.deployment import DeploymentPolicy

FIXTURES = Path(__file__).parent / "fixtures" / "upgrade"


class UpgradeFromPreviousTests(unittest.TestCase):
    version = "d658332"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"
        shutil.copytree(FIXTURES / self.version, self.data)
        if os.name != "nt":
            # Git does not keep file modes; a real installation's security
            # directory is private (the store refuses a readable key file).
            (self.data / "security").chmod(0o700)
            for path in (self.data / "security").iterdir():
                path.chmod(0o600)
        self.expected = json.loads((self.data / "expected.json").read_text(encoding="utf-8"))
        self.security_dir = self.data / "security"

    def test_accounts_and_audit_chain_survive(self):
        store = SecurityStore(self.security_dir)
        self.assertGreater(store.verify_audit_integrity(), 0)
        admin = store.login("site_admin", "StrongAdminPassword#1")
        self.assertEqual(store.authenticate(admin.session).role, Role.ADMIN)
        operator = store.login("lab_operator", "StrongOperatorPassword#2")
        self.assertEqual(store.authenticate(operator.session).role, Role.OPERATOR)

    def test_chamber_catalogue_and_lan_setting_survive(self):
        registry = ChamberRegistry(
            security=SecurityStore(self.security_dir),
            deployment_policy=DeploymentPolicy.from_env({}), process_env={},
            catalogue=self.security_dir / "chambers.json",
            legacy_settings=self.security_dir / "chamber_settings.json",
            runtime_options={"lease_directory": self.data / "leases",
                             "watchdog_root_provider": lambda: self.data / "wd"})
        # Release lease files before the temporary directory is removed
        # (Windows cannot delete files that are still open).
        self.addCleanup(lambda: asyncio.run(registry.close_all()))
        states = {s.chamber_id: (s.online, s.label) for s in registry.slots()}
        self.assertEqual(states, {"demo-chamber": (True, "Simulator"),
                                  "rig-b": (True, "Rig B")})
        self.assertFalse(registry.lan_allowed)  # the stored "refused" choice is kept

    def test_profiles_and_folders_survive(self):
        store = ProfileStore(self.data / "profiles" / "profiles.sqlite3")
        revision = store.get_revision("demo-chamber", self.expected["profile_id"])
        self.assertEqual(revision.header.name, "Upgrade soak")
        (step,) = revision.profile.steps
        self.assertEqual(step.target_temperature_c, Decimal("40"))
        self.assertEqual(step.dwell_s, Decimal("60"))
        folders = ProfileFolderStore(self.data / "profiles" / "profiles.folders.sqlite3")
        self.assertEqual(folders.placements("demo-chamber"),
                         {self.expected["profile_id"]: self.expected["folder_id"]})

    def test_completed_run_and_evidence_survive(self):
        store = RunStore(self.data / "runs")
        self.assertEqual(store.reconcile_startup(), [])  # nothing to recover
        run = store.get_run("demo-chamber", self.expected["run_id"])
        self.assertEqual(run["terminal_state"], "COMPLETED")
        events = store.list_events("demo-chamber", self.expected["run_id"], limit=50)
        self.assertEqual([e["kind"] for e in events][-1], "TERMINAL")

    def test_upgraded_data_can_be_backed_up(self):
        backup = backup_application_data(
            self.security_dir, self.data / "profiles" / "profiles.sqlite3",
            self.data / "runs", self.data.parent / "backup")
        files = verify_application_backup(self.security_dir, backup)["files"]
        self.assertIn("runs/data/runs.sqlite3", files)
        self.assertIn("profiles/profiles.folders.sqlite3", files)


if __name__ == "__main__":
    unittest.main()
