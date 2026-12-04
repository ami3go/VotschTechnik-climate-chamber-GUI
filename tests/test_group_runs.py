"""MC-08: one profile on several chambers, now or scheduled (simulation only)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chamber_web.composition.chamber_registry import ChamberRegistry
from chamber_web.composition.group_runs import GroupRunService
from chamber_web.domain.chamber import ChamberSafetyError, OperationState
from chamber_web.hil.chamber_settings import ChamberSettings
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.security.auth import AuthenticationError, AuthorizationError, SecurityStore
from chamber_web.security.deployment import DeploymentPolicy
from chamber_web.services.profile_editor import ProfileEditorService
from chamber_web.services.profile_execution import ProfileExecutionService

PASSWORD = "StrongAdminPassword#1"


class FakeTime:
    def __init__(self, start: float = 1_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class GroupRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.security = SecurityStore(self.root / "security")
        self.security.bootstrap_admin("admin_user", PASSWORD)
        self.admin = self.security.login("admin_user", PASSWORD)
        self.registry = ChamberRegistry(
            security=self.security, deployment_policy=DeploymentPolicy.from_env({}),
            process_env={}, catalogue=self.root / "chambers.json",
            legacy_settings=self.root / "legacy.json",
            runtime_options={"lease_directory": self.root / "leases",
                             "simulated_slew_c_per_s": 0.0})
        await self.registry.start_all()
        for cid in ("sim-b", "sim-c"):
            await self.registry.add(self.admin.session, self.admin.csrf, PASSWORD,
                                    ChamberSettings(chamber_type="simulator", chamber_id=cid))
        self.store = ProfileStore(self.root / "profiles.sqlite3")
        self.services: dict[str, ProfileExecutionService] = {}
        self.time = FakeTime()
        self.groups = GroupRunService(registry=self.registry,
                                      security_provider=lambda: self.security,
                                      execution_provider=self.execution,
                                      clock=self.time, sleep=self.time.sleep)
        editor = ProfileEditorService(self.store, "demo-chamber")
        saved = editor.save(editor.new_draft())
        self.profile_id, self.revision = saved.profile_id, saved.viewed_revision

    async def asyncTearDown(self):
        await self.groups.shutdown()
        for service in self.services.values():
            await service.shutdown()
        await self.registry.close_all()

    def execution(self, chamber_id: str) -> ProfileExecutionService:
        if chamber_id not in self.services:
            runtime = self.registry.get(chamber_id)
            self.services[chamber_id] = ProfileExecutionService(
                runtime.manager, self.store, self.security, chamber_id, simulation=True)
        return self.services[chamber_id]

    def states(self):
        return {cid: (s.runner.state.value if s.runner and s.runner.state else None)
                for cid, s in self.services.items()}

    async def test_group_starts_the_same_revision_on_every_chamber(self):
        group = await self.groups.start_group(
            self.admin.session, self.admin.csrf, "demo-chamber", self.profile_id,
            self.revision, ["demo-chamber", "sim-b", "sim-c"])
        self.assertEqual(group.status, "RUNNING")
        self.assertTrue(all(m.status == "STARTED" and m.run_id for m in group.members))
        # The revision was copied into each target library with identical content.
        source = self.store.get_revision("demo-chamber", self.profile_id, revision=self.revision)
        for member in group.members:
            copy = self.store.get_revision(member.chamber_id, member.profile_id,
                                           revision=member.revision)
            self.assertEqual(copy.sha256, source.sha256)
        # Runs are independent: stopping one leaves the others running.
        await asyncio.to_thread(self.services["sim-b"].cancel,
                                self.admin.session, self.admin.csrf)
        for _ in range(100):
            if self.states()["sim-b"] in ("CANCELLED", "COMPLETED"):
                break
            await asyncio.sleep(0.02)
        states = self.groups.member_states(group)
        self.assertIn(states["sim-b"], ("CANCELLED", "STOP_REQUESTED"))
        self.assertNotIn(states["demo-chamber"], ("CANCELLED", "STOP_REQUESTED"))
        # An explicit group STOP sends each remaining chamber its own STOP.
        errors = await self.groups.stop_group(self.admin.session, self.admin.csrf,
                                              group.group_id)
        self.assertEqual(errors, [])

    async def test_copy_is_deduplicated_by_content_hash(self):
        group = await self.groups.start_group(
            self.admin.session, self.admin.csrf, "demo-chamber", self.profile_id,
            self.revision, ["demo-chamber", "sim-b"])
        await self.groups.stop_group(self.admin.session, self.admin.csrf, group.group_id)
        for service in self.services.values():
            await service.shutdown()
        self.assertEqual(len(self.store.list_profiles("sim-b")), 1)
        pid, rev, _ = self.groups._copy_revision("demo-chamber", self.profile_id,
                                                 self.revision, "sim-b")
        self.assertEqual((pid, rev), (group.members[1].profile_id, group.members[1].revision))
        self.assertEqual(len(self.store.list_profiles("sim-b")), 1)

    async def test_preflight_refuses_before_any_chamber_starts(self):
        runtime = self.registry.get("sim-c")
        token = runtime.manager.claim_operator("sim-c", "someone")
        runtime.manager.start("sim-c", operator_token=token)  # not STOPPED any more
        self.assertEqual(runtime.manager.status("sim-c").operation_state, OperationState.RUNNING)
        with self.assertRaisesRegex(ChamberSafetyError, "sim-c is not ready"):
            await self.groups.start_group(
                self.admin.session, self.admin.csrf, "demo-chamber", self.profile_id,
                self.revision, ["demo-chamber", "sim-b", "sim-c"])
        self.assertTrue(all(state is None for state in self.states().values()))
        self.assertEqual(self.groups.groups()[0].status, "FAILED")

    async def test_a_failed_start_cancels_members_already_started(self):
        original = ProfileExecutionService.start_async

        async def flaky(service, *args, **kwargs):
            if service.chamber_id == "sim-c":
                raise ChamberSafetyError("simulated start failure")
            return await original(service, *args, **kwargs)
        with patch.object(ProfileExecutionService, "start_async", flaky), \
                self.assertRaisesRegex(ChamberSafetyError, "simulated start failure"):
            await self.groups.start_group(
                self.admin.session, self.admin.csrf, "demo-chamber", self.profile_id,
                self.revision, ["demo-chamber", "sim-b", "sim-c"])
        group = self.groups.groups()[0]
        statuses = {m.chamber_id: m.status for m in group.members}
        self.assertEqual(statuses, {"demo-chamber": "CANCELLED_BY_GROUP",
                                    "sim-b": "CANCELLED_BY_GROUP", "sim-c": "NOT_STARTED"})
        self.assertEqual(group.status, "FAILED")

    async def test_group_rules(self):
        args = (self.admin.session, self.admin.csrf, "demo-chamber", self.profile_id,
                self.revision)
        for targets, message in ((["demo-chamber"], "2 to"),
                                 (["demo-chamber", "demo-chamber"], "only once"),
                                 (["sim-b", "sim-c"], "own chamber"),
                                 (["demo-chamber", "ghost"], "not online")):
            with self.subTest(targets=targets), self.assertRaisesRegex(ChamberSafetyError, message):
                await self.groups.start_group(*args, targets)

    async def test_viewer_cannot_start_a_group(self):
        from chamber_web.security.auth import Role
        self.security.create_user(self.admin.session, self.admin.csrf, "viewer_user",
                                  "ViewerPassword#12", Role.VIEWER)
        viewer = self.security.login("viewer_user", "ViewerPassword#12")
        with self.assertRaises(AuthorizationError):
            await self.groups.start_group(viewer.session, viewer.csrf, "demo-chamber",
                                          self.profile_id, self.revision,
                                          ["demo-chamber", "sim-b"])

    async def test_scheduled_group_starts_at_the_due_time_with_the_users_authority(self):
        group = await self.groups.schedule_group(
            self.admin.session, self.admin.csrf, PASSWORD, "demo-chamber", self.profile_id,
            self.revision, ["demo-chamber", "sim-b"], self.time.now + 3600)
        self.assertEqual(group.status, "SCHEDULED")
        scheduler_session = group._session[0]
        await asyncio.wait_for(group._task, timeout=10)
        self.assertEqual(group.status, "RUNNING")
        self.assertTrue(all(m.status == "STARTED" for m in group.members))
        # The dedicated session is closed once the start is done.
        with self.assertRaises(AuthenticationError):
            self.security.authenticate(scheduler_session)
        await self.groups.stop_group(self.admin.session, self.admin.csrf, group.group_id)

    async def test_revoked_schedule_session_starts_nothing(self):
        group = await self.groups.schedule_group(
            self.admin.session, self.admin.csrf, PASSWORD, "demo-chamber", self.profile_id,
            self.revision, ["demo-chamber", "sim-b"], self.time.now + 600)
        self.security.logout(group._session[0])  # e.g. account disabled / session revoked
        await asyncio.wait_for(group._task, timeout=10)
        self.assertEqual(group.status, "FAILED")
        self.assertTrue(all(state is None for state in self.states().values()))

    async def test_schedule_limits_password_and_cancel(self):
        args = (self.admin.session, self.admin.csrf)
        common = ("demo-chamber", self.profile_id, self.revision, ["demo-chamber", "sim-b"])
        with self.assertRaisesRegex(ChamberSafetyError, "at least"):
            await self.groups.schedule_group(*args, PASSWORD, *common, self.time.now + 5)
        with self.assertRaisesRegex(ChamberSafetyError, "session lifetime"):
            await self.groups.schedule_group(*args, PASSWORD, *common,
                                             self.time.now + 9 * 3600)
        with self.assertRaises(AuthenticationError):
            await self.groups.schedule_group(*args, "wrong-password-12", *common,
                                             self.time.now + 600)
        group = await self.groups.schedule_group(*args, PASSWORD, *common,
                                                 self.time.now + 600)
        # A chamber in a pending schedule cannot join another group.
        with self.assertRaisesRegex(ChamberSafetyError, "already in group"):
            await self.groups.start_group(*args, "demo-chamber", self.profile_id,
                                          self.revision, ["demo-chamber", "sim-c"])
        self.groups.cancel_schedule(*args, group.group_id)
        self.assertEqual(group.status, "CANCELLED")
        with self.assertRaises(asyncio.CancelledError):
            await group._task
        self.assertTrue(all(state is None for state in self.states().values()))

    async def test_shutdown_cancels_pending_schedules(self):
        group = await self.groups.schedule_group(
            self.admin.session, self.admin.csrf, PASSWORD, "demo-chamber", self.profile_id,
            self.revision, ["demo-chamber", "sim-b"], self.time.now + 600)
        await self.groups.shutdown()
        self.assertEqual(group.status, "CANCELLED")
        self.assertIn("shut down", group.error)


if __name__ == "__main__":
    unittest.main()
