"""Several browsers and operators at once against one chamber (simulator).

A lab has several people signed in: viewers polling the dashboard, one
operator holding the lease and changing the setpoint, another operator whose
commands must be refused, and an administrator signing in and out. Every
poll authenticates against the security SQLite database, and CI has seen one
``database is locked`` error. This test runs that mix for a few seconds and
fails on any SQLite lock error, any unexpected exception, or a client that
made no progress.
"""
from __future__ import annotations

import asyncio
import faulthandler
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from chamber_web.bootstrap import create_demo_control_services
from chamber_web.security.auth import Role, SecurityStore
from chamber_web.services.manual_control import ManualState

DURATION_S = 4.0
VIEWERS = 8


class ConcurrentClientsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.security = SecurityStore(root / "security")
        self.security.bootstrap_admin("site_admin", "StrongAdminPassword#1")
        admin = self.security.login("site_admin", "StrongAdminPassword#1")
        for name, role in (("op_one", Role.OPERATOR), ("op_two", Role.OPERATOR),
                           *((f"viewer_{i}", Role.VIEWER) for i in range(VIEWERS))):
            self.security.create_user(admin.session, admin.csrf, name,
                                      "StrongClientPassword#3", role)
        self.dashboard, self.manual = create_demo_control_services(
            self.security, lease_directory=root / "leases")
        self.chamber = self.manual.chamber_id
        asyncio.run(self.dashboard.poll_once())
        self.addCleanup(lambda: asyncio.run(self.dashboard.close()))

    def login(self, name, password="StrongClientPassword#3"):
        return self.security.login(name, password)

    def test_many_clients_never_hit_sqlite_lock_errors(self):
        stop = threading.Event()
        errors: list[str] = []
        progress: dict[str, int] = {}

        def client(name, body):
            count = 0
            try:
                while not stop.is_set():
                    body()
                    count += 1
            except sqlite3.OperationalError as exc:
                errors.append(f"{name}: SQLite {exc}")
            except Exception as exc:  # noqa: BLE001 - every failure is reported
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
            progress[name] = count

        def viewer(tokens):
            # What a dashboard page does every refresh: authenticate and read
            # the server-owned views (pages never poll the device themselves).
            def body():
                self.security.authenticate(tokens.session, touch=False)
                self.manual.view(tokens.session, self.chamber)
                self.dashboard.view()
                time.sleep(0.02)
            return body

        def poller():
            # The server polls the chamber from ONE event loop (DashboardService
            # serializes polls with an asyncio.Lock bound to that loop).
            async def loop():
                while not stop.is_set():
                    await self.dashboard.poll_once()
                    await asyncio.sleep(0.05)
            try:
                asyncio.run(loop())
                progress["poller"] = 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"poller: {type(exc).__name__}: {exc}")

        owner = self.login("op_one")
        assert self.manual.command(owner.session, owner.csrf, self.chamber,
                                   "claim").state is ManualState.CONFIRMED
        targets = iter([30.0, 25.0] * 10_000)

        def owner_body():
            outcome = self.manual.command(owner.session, owner.csrf, self.chamber,
                                          "set_temperature", target_c=next(targets))
            if outcome.state is not ManualState.CONFIRMED:
                raise AssertionError(f"owner command not confirmed: {outcome.message}")
            time.sleep(0.05)

        intruder = self.login("op_two")

        def intruder_body():
            outcome = self.manual.command(intruder.session, intruder.csrf, self.chamber,
                                          "set_temperature", target_c=35.0)
            if outcome.state is ManualState.CONFIRMED:
                raise AssertionError("a non-owner command was confirmed")
            if "lock" in outcome.message.lower() and "database" in outcome.message.lower():
                raise AssertionError(f"refused for the wrong reason: {outcome.message}")
            time.sleep(0.05)

        def admin_body():
            session = self.security.login("site_admin", "StrongAdminPassword#1")
            self.security.authenticate(session.session, touch=True)
            self.security.logout(session.session)

        threads = [threading.Thread(target=client, args=(f"viewer_{i}",
                                                         viewer(self.login(f"viewer_{i}"))))
                   for i in range(VIEWERS)]
        threads += [threading.Thread(target=client, args=("owner", owner_body)),
                    threading.Thread(target=client, args=("intruder", intruder_body)),
                    threading.Thread(target=client, args=("admin", admin_body)),
                    threading.Thread(target=poller)]
        for thread in threads:
            thread.start()
        time.sleep(DURATION_S)
        stop.set()
        for thread in threads:
            thread.join(30)
        if [t for t in threads if t.is_alive()]:
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        self.assertFalse([t for t in threads if t.is_alive()], "a client hung")
        self.assertFalse(errors, "\n".join(errors))
        self.assertEqual(len(progress), VIEWERS + 4)
        idle = {name: n for name, n in progress.items() if n == 0}
        self.assertEqual(idle, {}, f"clients made no progress: {progress}")
        # The lease never moved to the intruder.
        self.assertTrue(self.manual.view(owner.session, self.chamber).owned_by_actor)


if __name__ == "__main__":
    unittest.main()
