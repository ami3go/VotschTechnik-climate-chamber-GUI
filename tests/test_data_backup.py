"""Signed backup / verify / staged restore of all persistent application data."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from chamber_web import maintenance
from chamber_web.persistence.data_backup import (
    backup_application_data, stage_application_restore, verify_application_backup,
)
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.persistence.runs import RunStore
from chamber_web.security.auth import AuthenticationError, SecurityStore
from chamber_web.security.backup import BackupError

ADMIN = ("site_admin", "StrongAdminPassword#1")


class DataBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.security_dir = self.root / "live" / "security"
        self.security = SecurityStore(self.security_dir)
        self.security.bootstrap_admin(*ADMIN)
        self.session = self.security.login(*ADMIN)
        (self.security_dir / "chambers.json").write_text('{"chambers": []}', encoding="utf-8")
        # The store creates its own audit key; a cookie secret stands in for the
        # NiceGUI one. Neither may ever be copied into a backup.
        self.assertTrue((self.security_dir / "audit_hmac_key").is_file())
        (self.security_dir / "nicegui_cookie_secret").write_bytes(os.urandom(32))
        self.profile_db = self.root / "live" / "state" / "profiles.sqlite3"
        ProfileStore(self.profile_db)
        self.run_root = self.root / "live" / "runs"
        RunStore(self.run_root)
        evidence = self.run_root / "data" / "chambers" / "demo" / "run-1.json"
        evidence.parent.mkdir(parents=True)
        evidence.write_text('{"run": 1}', encoding="utf-8")

    def backup(self, name="backup") -> Path:
        return backup_application_data(self.security_dir, self.profile_db,
                                       self.run_root, self.root / name)

    def test_backup_covers_all_data_and_verifies(self):
        backup = self.backup()
        payload = verify_application_backup(self.security_dir, backup)
        files = set(payload["files"])
        self.assertTrue({"security/security.sqlite3", "security/chambers.json",
                         "profiles/profiles.sqlite3", "runs/data/runs.sqlite3",
                         "runs/data/chambers/demo/run-1.json"} <= files)
        self.assertTrue(payload["files"]["runs/data/runs.sqlite3"]["sqlite"])

    def test_secrets_are_never_copied(self):
        backup = self.backup()
        names = {p.name for p in backup.rglob("*")}
        for secret in ("audit_hmac_key", "nicegui_cookie_secret", "backup_signing_key"):
            self.assertNotIn(secret, names)
        self.assertNotIn(b"backup_signing_key",
                         (backup / "manifest.json").read_bytes())

    def test_existing_destination_is_refused(self):
        (self.root / "backup").mkdir()
        with self.assertRaisesRegex(BackupError, "already exists"):
            self.backup()

    def test_tampered_added_or_unsigned_content_is_rejected(self):
        backup = self.backup()
        evidence = backup / "runs" / "data" / "chambers" / "demo" / "run-1.json"
        evidence.write_text('{"run": 2}', encoding="utf-8")
        with self.assertRaisesRegex(BackupError, "mismatch"):
            verify_application_backup(self.security_dir, backup)

        backup = self.backup("backup-2")
        (backup / "runs" / "extra.txt").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(BackupError, "not in the signed manifest"):
            verify_application_backup(self.security_dir, backup)

        backup = self.backup("backup-3")
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        manifest["payload"]["created_utc"] += 1
        (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(BackupError, "signature"):
            verify_application_backup(self.security_dir, backup)

    def test_path_traversal_in_manifest_is_rejected(self):
        from chamber_web.persistence.data_backup import _safe_relative
        for name in ("../x", "/etc/passwd", "security/../../x", "other/x", "runs\\..\\x"):
            with self.assertRaises(BackupError):
                _safe_relative(name)

    def test_staged_restore_revokes_sessions_and_returns_environment(self):
        backup = self.backup()
        target = self.root / "restored"
        env = stage_application_restore(self.security_dir, backup, target)
        self.assertEqual(env["CHAMBER_SECURITY_DIR"],
                         str((target / "security").resolve()))
        self.assertEqual(env["CHAMBER_PROFILE_DB"],
                         str((target / "profiles" / "profiles.sqlite3").resolve()))
        self.assertEqual(env["CHAMBER_RUN_JOURNAL_DIR"], str((target / "runs").resolve()))
        restored = SecurityStore(target / "security")
        with self.assertRaises(AuthenticationError):
            restored.authenticate(self.session.session)
        self.assertIsNotNone(restored.login(*ADMIN))  # accounts preserved
        RunStore(target / "runs")  # the journal opens without integrity errors
        with closing(sqlite3.connect(target / "profiles" / "profiles.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        # Never over existing data.
        with self.assertRaisesRegex(BackupError, "new empty directory"):
            stage_application_restore(self.security_dir, backup, target)

    def test_backup_while_run_journal_is_being_written(self):
        journal = self.run_root / "data" / "runs.sqlite3"
        with closing(sqlite3.connect(journal)) as db:
            db.execute("CREATE TABLE scratch (n INTEGER, pad BLOB)")
            # > 1000 pages, so a stepped copy would need several steps.
            db.executemany("INSERT INTO scratch VALUES (?, zeroblob(4000))",
                           ((i,) for i in range(2000)))
            db.commit()
        stop = threading.Event()
        failures: list[BaseException] = []

        def writer():
            with closing(sqlite3.connect(journal, timeout=10, isolation_level=None)) as db:
                n = 0
                while not stop.is_set():
                    try:
                        db.execute("INSERT INTO scratch VALUES (?, NULL)", (n,))
                    except BaseException as exc:  # pragma: no cover
                        failures.append(exc)
                        return
                    n += 1
                    stop.wait(0.01)  # a profile run appends samples continuously

        thread = threading.Thread(target=writer)
        thread.start()
        backups: list[Path] = []
        worker = threading.Thread(
            target=lambda: backups.extend(self.backup(f"live-{i}") for i in range(5)))
        try:
            worker.start()
            worker.join(60)  # bounded: a backup must never hang behind writers
            self.assertFalse(worker.is_alive(), "backup did not finish while writes continued")
        finally:
            stop.set()
            thread.join()
        self.assertEqual(len(backups), 5)
        self.assertEqual(failures, [])
        for backup in backups:
            verify_application_backup(self.security_dir, backup)
            with closing(sqlite3.connect(backup / "runs" / "data" / "runs.sqlite3")) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_cli_backup_and_verify(self):
        parser = argparse.ArgumentParser()
        maintenance.add_arguments(parser)
        env = {"CHAMBER_SECURITY_DIR": str(self.security_dir),
               "CHAMBER_PROFILE_DB": str(self.profile_db),
               "CHAMBER_RUN_JOURNAL_DIR": str(self.run_root),
               maintenance.UNATTENDED_ENV: "1"}
        destination = self.root / "cli-backup"
        with patch.dict(os.environ, env), patch.object(maintenance, "banner"):
            self.assertEqual(maintenance.run(
                parser.parse_args(["--backup-data", str(destination)])), 0)
            self.assertEqual(maintenance.run(
                parser.parse_args(["--verify-data", str(destination)])), 0)
            with self.assertRaises(ValueError):
                maintenance.run(parser.parse_args(
                    ["--backup-data", str(destination), "--verify-data", str(destination)]))


if __name__ == "__main__":
    unittest.main()
