"""Long-run behaviour of scripts/hil_soak.py without any chamber connection.

The physical soak had only ever run for ~27 min. GENERAL-profile sessions
expire after 30 min idle / 8 h absolute, which made every longer soak abort.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from chamber_web.security.auth import AuthenticationError, Role, SecurityStore
from scripts import hil_soak


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class SoakSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = FakeClock()
        # Wall clock (sessions) and monotonic clock (soak) advance together.
        monotonic = patch.object(hil_soak.time, "monotonic", self.clock)
        monotonic.start()
        self.addCleanup(monotonic.stop)
        self.security = SecurityStore(self.root / "security", clock=self.clock)
        self.security.bootstrap_admin(*hil_soak.ADMIN)
        admin = self.security.login(*hil_soak.ADMIN)
        self.security.create_user(admin.session, admin.csrf, *hil_soak.OPERATOR, Role.OPERATOR)
        self.soak = hil_soak.Soak(SimpleNamespace(), self.root / "evidence", deadline_s=1e9)
        self.soak.security = self.security
        self.soak.admin = admin
        self.soak.operator = self.security.login(*hil_soak.OPERATOR)
        self.soak.logged_in_at = self.clock.now

    def _sample_for(self, seconds: float, step_s: float = hil_soak.SAMPLE_S) -> None:
        """Mimic hold(): sample every ``step_s``, then read the view as sample() does.

        ManualControlService.view() authenticates with touch=False, so sampling
        itself never extends any session (an earlier version of this helper
        wrongly touched admin here and hid the admin expiry seen at 1815 s on the
        emulator rehearsal).
        """
        for _ in range(int(seconds / step_s)):
            self.clock.now += step_s
            self.soak.keep_sessions_alive()
            self.security.authenticate(self.soak.admin.session, touch=False)

    def test_both_sessions_survive_hold_longer_than_idle_timeout(self):
        self._sample_for(2 * 3600)
        for tokens, role in ((self.soak.operator, Role.OPERATOR), (self.soak.admin, Role.ADMIN)):
            actor = self.security.authenticate(tokens.session, csrf=tokens.csrf, mutation=True)
            self.assertEqual(actor.role, role)

    def test_untouched_operator_session_would_expire_without_keepalive(self):
        operator = self.soak.operator
        self.clock.now += 1801
        with self.assertRaises(AuthenticationError):
            self.security.authenticate(operator.session)

    def test_sessions_renewed_before_absolute_limit_for_24h_run(self):
        first_admin, first_operator = self.soak.admin, self.soak.operator
        # 10-minute steps (inside the 30-minute idle timeout) exercise the same
        # 6-hourly renewals as 5 s samples: 144 instead of 17 280 iterations,
        # each a few SQLite commits (the 5 s version ran >300 s on Windows CI).
        self._sample_for(24 * 3600, step_s=600.0)
        self.assertNotEqual(self.soak.admin.session, first_admin.session)
        self.assertNotEqual(self.soak.operator.session, first_operator.session)
        for tokens in (self.soak.admin, self.soak.operator):
            self.security.authenticate(tokens.session, csrf=tokens.csrf, mutation=True)
        events = [e["event"] for e in self.soak.events]
        self.assertEqual(events.count("sessions_renewed"), 4)  # at 6, 12, 18, 24 h


class SoakReconcileTests(unittest.TestCase):
    """A verified operator STOP no longer latches; reconcile is refused without a latch."""

    def _soak(self, latched: bool):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        soak = hil_soak.Soak(SimpleNamespace(), Path(tmp.name), deadline_s=1e9)
        soak.admin = SimpleNamespace(session="a", csrf="c")
        soak.manual = SimpleNamespace(
            chamber_id="emu", view=lambda *_: SimpleNamespace(stop_latched=latched))
        return soak

    def test_no_reconcile_after_unlatched_stop(self):
        soak = self._soak(latched=False)
        with patch.object(hil_soak.Soak, "require") as require:
            soak.reconcile_if_latched()
        require.assert_not_called()
        self.assertEqual(soak.events[-1]["event"], "reconcile_not_needed")

    def test_reconcile_when_latched(self):
        soak = self._soak(latched=True)
        with patch.object(hil_soak.Soak, "require") as require:
            soak.reconcile_if_latched()
        require.assert_called_once_with(soak.admin, "reconcile")


class SoakSummaryTests(unittest.TestCase):
    def test_summary_written_and_not_passed_when_postcheck_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence"
            hil = SimpleNamespace(temperature_min_c=20.0, temperature_max_c=30.0)
            with patch.object(hil_soak, "require_hil_pin"), \
                 patch.object(hil_soak, "hil_authorization_from_env", return_value=hil), \
                 patch.object(hil_soak.Soak, "precheck", return_value=23.0), \
                 patch.object(hil_soak.Soak, "connect", side_effect=RuntimeError("link down")), \
                 patch.object(hil_soak.Soak, "postcheck",
                              side_effect=ConnectionError("no route to chamber")):
                result = hil_soak.main(["--evidence", str(evidence), "--stop-retry-s", "0"])
            self.assertEqual(result, 1)
            summary = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "ABORTED")
            self.assertIn("link down", summary["reason"])
            self.assertIn("final STOPPED unverified", summary["reason"])
            timeline = (evidence / "timeline.jsonl").read_text(encoding="utf-8")
            self.assertIn("postcheck_failed", timeline)


class FakeChamber:
    """Direct-driver stand-in: ``stop()`` takes effect only if ``stop_works``."""

    def __init__(self, *, running: bool, stop_works: bool = True,
                 serial: str = "99990000000001") -> None:
        self.serial_number = serial
        self.is_running = running
        self.stop_works = stop_works
        self.temperature_set_point = 23.0
        self.temperature_measured = 24.0
        self.stop_calls = 0

    def stop(self, verify_timeout: float = 3.0) -> None:
        self.stop_calls += 1
        if self.stop_works:
            self.is_running = False

    def disconnect(self) -> None:
        pass


class SoakFinalStopTests(unittest.TestCase):
    """fault-silence rehearsal: one STOP attempt during a 25 s silence left it RUNNING."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.soak = hil_soak.Soak(SimpleNamespace(expected_serial="99990000000001"),
                                  Path(tmp.name), deadline_s=1e9)
        self.clock = FakeClock()
        for target, value in ((hil_soak.time, "monotonic"), (hil_soak.time, "sleep")):
            fake = self.clock if value == "monotonic" else self._sleep
            patcher = patch.object(target, value, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _sleep(self, seconds: float) -> None:
        self.clock.now += seconds

    def test_unverified_direct_stop_raises(self):
        chamber = FakeChamber(running=True, stop_works=False)
        with patch.object(hil_soak.Soak, "direct", return_value=chamber), \
             self.assertRaisesRegex(RuntimeError, "not verified"):
            self.soak.postcheck(23.0)

    def test_never_commands_a_device_with_a_different_serial(self):
        """fault-serial rehearsal: postcheck wrote the setpoint to serial ...0002."""
        swapped = FakeChamber(running=True, serial="99990000000002")
        swapped.temperature_set_point = 25.0
        with patch.object(hil_soak.Soak, "direct", return_value=swapped), \
             self.assertRaisesRegex(hil_soak.Abort, "identity changed"):
            self.soak.postcheck_with_retry(23.0, window_s=20)
        self.assertEqual(swapped.stop_calls, 0)
        self.assertTrue(swapped.is_running)
        self.assertEqual(swapped.temperature_set_point, 25.0)

    def test_stops_once_authorized_identity_returns(self):
        swapped = FakeChamber(running=True, serial="99990000000002")
        authorized = FakeChamber(running=True)
        with patch.object(hil_soak.Soak, "direct", side_effect=[swapped, authorized]):
            self.soak.postcheck_with_retry(23.0, window_s=20)
        self.assertEqual(swapped.stop_calls, 0)
        self.assertFalse(authorized.is_running)

    def test_retries_until_device_answers_and_stop_verified(self):
        silent = ConnectionError("timed out")
        chamber = FakeChamber(running=True)
        with patch.object(hil_soak.Soak, "direct",
                          side_effect=[silent, silent, silent, chamber]):
            self.soak.postcheck_with_retry(23.0, window_s=120)
        self.assertFalse(chamber.is_running)
        self.assertEqual(chamber.stop_calls, 1)
        retries = [e for e in self.soak.events if e["event"] == "postcheck_retry"]
        self.assertEqual(len(retries), 3)

    def test_gives_up_after_window_and_reraises(self):
        with patch.object(hil_soak.Soak, "direct", side_effect=ConnectionError("down")), \
             self.assertRaises(ConnectionError):
            self.soak.postcheck_with_retry(23.0, window_s=30)
        retries = [e for e in self.soak.events if e["event"] == "postcheck_retry"]
        self.assertEqual(len(retries), 7)  # t = 0, 5, ..., 30 s
        self.assertLessEqual(self.clock.now - 1_000_000.0, 30)


class SoakPrecheckRefusalTests(unittest.TestCase):
    def test_running_chamber_refused_with_summary_and_no_connect(self):
        with tempfile.TemporaryDirectory() as tmp:
            evidence = Path(tmp) / "evidence"
            hil = SimpleNamespace(temperature_min_c=20.0, temperature_max_c=30.0)
            with patch.object(hil_soak, "require_hil_pin"), \
                 patch.object(hil_soak, "hil_authorization_from_env", return_value=hil), \
                 patch.object(hil_soak.Soak, "precheck",
                              side_effect=hil_soak.Abort("chamber already RUNNING")), \
                 patch.object(hil_soak.Soak, "connect") as connect, \
                 patch.object(hil_soak.Soak, "postcheck") as postcheck:
                result = hil_soak.main(["--evidence", str(evidence)])
            self.assertEqual(result, 1)
            connect.assert_not_called()
            postcheck.assert_not_called()  # refusal never commands the chamber
            summary = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "REFUSED")
            self.assertIn("already RUNNING", summary["reason"])


if __name__ == "__main__":
    unittest.main()
