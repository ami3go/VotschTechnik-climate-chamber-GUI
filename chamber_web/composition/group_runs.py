"""MC-08: run one saved profile revision on several chambers, now or at a set time.

Safety model:

* Each member chamber runs through its **own** G06 ``ProfileExecutionService``
  with every existing admission rule (mode, watchdog, H02 permit, verified
  STOPPED, manual-lease handoff, unapproved-template refusal). This module adds
  no new path to the hardware.
* **All-or-nothing start.** Every member must pass preflight; if any start
  fails, runs already started in the group are cancelled (each chamber's own
  STOP) and the group is marked FAILED.
* **No coupling after start.** Members then run independently. A fault or STOP
  on one chamber never stops another automatically; "Stop group" is an
  explicit user action that sends each chamber its own STOP.
* **Schedules use the scheduling user's authority, not a new one.** Creating a
  schedule needs the user's password and opens a dedicated session for that
  user; at the due time the start is authorized by that session exactly like a
  click, so a disabled account, changed role or revoked session prevents the
  start. A schedule cannot be set beyond the session lifetime. Schedules live
  in memory: a server restart cancels them (nothing starts after a restart).
* The revision is copied into each target chamber's profile library (deduped by
  archive SHA-256), so every chamber keeps its own immutable revision and run
  record. The group record keeps the source chamber/profile/revision/hash.
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from chamber_web.domain.chamber import ChamberSafetyError, validate_chamber_id
from chamber_web.security.auth import Role
from chamber_web.security.guards import Permission, require_permission

MIN_SCHEDULE_LEAD_S = 30.0
SESSION_MARGIN_S = 300.0
MAX_GROUP_MEMBERS = 8
TERMINAL_STATES = {"COMPLETED", "CANCELLED", "FAULT", "UNKNOWN"}


@dataclass
class GroupMember:
    chamber_id: str
    profile_id: str = ""
    revision: int = 0
    run_id: str = ""
    status: str = "PENDING"  # PENDING, STARTED, NOT_STARTED, CANCELLED_BY_GROUP
    error: str = ""


@dataclass
class GroupRun:
    group_id: str
    created_by: str
    created_at_utc: str
    source_chamber_id: str
    source_profile_id: str
    source_revision: int
    source_sha256: str
    profile_name: str
    members: list[GroupMember]
    scheduled_for_utc: str = ""
    status: str = "PREPARING"  # SCHEDULED, STARTING, RUNNING, FAILED, CANCELLED, FINISHED
    error: str = ""
    _task: asyncio.Task | None = field(default=None, repr=False, compare=False)
    _session: tuple[str, str] | None = field(default=None, repr=False, compare=False)


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class GroupRunService:
    def __init__(self, *, registry, security_provider: Callable,
                 execution_provider: Callable[[str], object],
                 clock: Callable[[], float] = time.time,
                 sleep: Callable = asyncio.sleep):
        self._registry = registry
        self._security = security_provider
        self._execution = execution_provider
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()
        self._groups: dict[str, GroupRun] = {}

    # --- helpers -----------------------------------------------------------
    def _actor(self, session, csrf):
        actor = self._security().authenticate(session, csrf=csrf, mutation=True)
        require_permission(actor, Permission.PROFILE_RUN)
        return actor

    def _audit(self, actor, action, result, chamber_id=None, detail=""):
        self._security().audit(actor, action, result, chamber_id=chamber_id, detail=detail)

    def _validate_targets(self, targets) -> list[str]:
        ids = [validate_chamber_id(t) for t in targets]
        if len(ids) != len(set(ids)):
            raise ChamberSafetyError("Each chamber can appear only once in a group")
        if not 2 <= len(ids) <= MAX_GROUP_MEMBERS:
            raise ChamberSafetyError(f"Choose 2 to {MAX_GROUP_MEMBERS} chambers")
        for cid in ids:
            if not self._registry.has(cid):
                raise ChamberSafetyError(f"Chamber {cid!r} is not online")
            with self._lock:
                busy = [g for g in self._groups.values()
                        if g.status in ("SCHEDULED", "STARTING")
                        and any(m.chamber_id == cid for m in g.members)]
            if busy:
                raise ChamberSafetyError(
                    f"Chamber {cid!r} is already in group {busy[0].group_id[:8]} "
                    f"({busy[0].status.lower()})")
        return ids

    def _copy_revision(self, source_cid, profile_id, revision, target_cid):
        """(profile_id, revision) of the same content in the target library."""
        store = self._execution(source_cid).store
        source = store.get_revision(source_cid, profile_id, revision=revision)
        if target_cid == source_cid:
            return profile_id, revision, source
        target_store = self._execution(target_cid).store
        for header in target_store.list_profiles(target_cid, limit=200):
            current = target_store.get_revision(target_cid, header.profile_id)
            if current.sha256 == source.sha256:
                return header.profile_id, current.revision, source
        created = target_store.create_profile(target_cid, source.profile,
                                              source_format="zip")
        return created.profile_id, created.current_revision, source

    def _new_group(self, actor, source_cid, profile_id, revision, ids) -> GroupRun:
        validate_chamber_id(source_cid)
        if source_cid not in ids:
            raise ChamberSafetyError("The profile's own chamber must be part of the group")
        source = self._execution(source_cid).store.get_revision(
            source_cid, profile_id, revision=revision)
        return GroupRun(uuid.uuid4().hex, actor.username, _utc(self._clock()),
                        source_cid, profile_id, revision, source.sha256,
                        source.profile.name, [GroupMember(cid) for cid in ids])

    # --- read API ------------------------------------------------------------
    def groups(self) -> tuple[GroupRun, ...]:
        with self._lock:
            groups = tuple(self._groups.values())
        for group in groups:
            self._refresh(group)
        return tuple(sorted(groups, key=lambda g: g.created_at_utc, reverse=True))

    def _refresh(self, group: GroupRun) -> None:
        if group.status != "RUNNING":
            return
        done = True
        for member in group.members:
            if member.status != "STARTED":
                continue
            try:
                runner = self._execution(member.chamber_id).runner
            except Exception:
                runner = None
            state = getattr(getattr(runner, "state", None), "value", None)
            snapshot = getattr(runner, "snapshot", None)
            if runner is None or getattr(snapshot, "run_id", None) != member.run_id:
                continue  # chamber removed or a later run replaced this one
            if state not in TERMINAL_STATES:
                done = False
        if done:
            group.status = "FINISHED"

    def member_states(self, group: GroupRun) -> dict[str, str]:
        states = {}
        for member in group.members:
            if member.status != "STARTED":
                states[member.chamber_id] = member.status
                continue
            try:
                runner = self._execution(member.chamber_id).runner
                snapshot = getattr(runner, "snapshot", None)
                if runner is not None and getattr(snapshot, "run_id", None) == member.run_id:
                    states[member.chamber_id] = runner.state.value
                    continue
            except Exception:
                pass
            states[member.chamber_id] = "ENDED"
        return states

    # --- immediate start -------------------------------------------------------------
    async def start_group(self, session, csrf, source_chamber_id: str, profile_id: str,
                          revision: int, targets) -> GroupRun:
        actor = self._actor(session, csrf)
        ids = self._validate_targets(targets)
        group = self._new_group(actor, source_chamber_id, profile_id, revision, ids)
        with self._lock:
            self._groups[group.group_id] = group
        await self._start(group, session, csrf, actor)
        return group

    async def _start(self, group: GroupRun, session, csrf, actor) -> None:
        group.status = "STARTING"
        try:
            # 1. Preflight every member before touching any chamber.
            for member in group.members:
                member.profile_id, member.revision, _ = await asyncio.to_thread(
                    self._copy_revision, group.source_chamber_id,
                    group.source_profile_id, group.source_revision, member.chamber_id)
                view = await asyncio.to_thread(self._execution(member.chamber_id).view, session)
                if not view.can_start:
                    raise ChamberSafetyError(
                        f"Chamber {member.chamber_id} is not ready to start "
                        f"({view.reason or view.controller_state})")
            # 2. Start each member; any failure cancels the ones already started.
            for member in group.members:
                execution = self._execution(member.chamber_id)
                try:
                    snapshot = await execution.start_async(
                        session, csrf, member.profile_id, member.revision)
                except Exception as exc:
                    member.status, member.error = "NOT_STARTED", f"{type(exc).__name__}: {exc}"
                    raise
                member.run_id, member.status = snapshot.run_id, "STARTED"
        except Exception as exc:
            group.status, group.error = "FAILED", f"{type(exc).__name__}: {exc}"
            for member in group.members:
                if member.status == "STARTED":
                    try:
                        await asyncio.to_thread(
                            self._execution(member.chamber_id).cancel, session, csrf)
                        member.status = "CANCELLED_BY_GROUP"
                    except Exception as cancel_exc:
                        member.error = f"group cancel failed: {cancel_exc}"
                elif member.status == "PENDING":
                    member.status = "NOT_STARTED"
            self._audit(actor, "profile.group.start", "FAILED",
                        detail=f"{group.group_id} {group.error}")
            raise
        group.status = "RUNNING"
        self._audit(actor, "profile.group.start", "SUCCESS",
                    detail=f"{group.group_id} {group.profile_name} r{group.source_revision} "
                           f"on {','.join(m.chamber_id for m in group.members)}")

    # --- scheduling ----------------------------------------------------------------------
    async def schedule_group(self, session, csrf, password: str, source_chamber_id: str,
                             profile_id: str, revision: int, targets,
                             start_at_utc: float) -> GroupRun:
        actor = self._actor(session, csrf)
        now = self._clock()
        lead = start_at_utc - now
        if lead < MIN_SCHEDULE_LEAD_S:
            raise ChamberSafetyError(
                f"Schedule at least {MIN_SCHEDULE_LEAD_S:.0f} s in the future")
        lifetime = self._security().session_lifetime_s()
        if lifetime is not None and lead > lifetime - SESSION_MARGIN_S:
            raise ChamberSafetyError(
                f"Schedules can be at most {(lifetime - SESSION_MARGIN_S) / 3600:.1f} h "
                "ahead (the session lifetime of the scheduling user)")
        ids = self._validate_targets(targets)
        group = self._new_group(actor, source_chamber_id, profile_id, revision, ids)
        # Dedicated session of the SAME user; password proves presence now.
        tokens = await asyncio.to_thread(self._security().login, actor.username, password)
        group._session = (tokens.session, tokens.csrf)
        group.scheduled_for_utc = _utc(start_at_utc)
        group.status = "SCHEDULED"
        with self._lock:
            self._groups[group.group_id] = group
        group._task = asyncio.get_running_loop().create_task(
            self._fire_when_due(group, start_at_utc), name="group-run-" + group.group_id)
        self._audit(actor, "profile.group.schedule", "SUCCESS",
                    detail=f"{group.group_id} at {group.scheduled_for_utc}")
        return group

    async def _fire_when_due(self, group: GroupRun, due: float) -> None:
        session, csrf = group._session
        idle = self._security().session_idle_timeout_s()
        keepalive = max(5.0, min(300.0, (idle or 900.0) / 3))
        try:
            while True:
                remaining = due - self._clock()
                if remaining <= 0:
                    break
                await self._sleep(min(keepalive, remaining))
                # Sliding idle timeout only; revocation or a role change
                # makes this fail and the schedule is abandoned.
                self._security().authenticate(session, touch=True)
            actor = self._actor(session, csrf)
            if group.status != "SCHEDULED":
                return
            await self._start(group, session, csrf, actor)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if group.status in ("SCHEDULED", "STARTING"):
                group.status, group.error = "FAILED", f"{type(exc).__name__}: {exc}"
        finally:
            try:
                self._security().logout(session)
            except Exception:
                pass
            group._session = None

    def cancel_schedule(self, session, csrf, group_id: str) -> None:
        actor = self._actor(session, csrf)
        with self._lock:
            group = self._groups.get(group_id)
        if group is None or group.status != "SCHEDULED":
            raise ChamberSafetyError("No such scheduled group")
        if actor.username != group.created_by and actor.role is not Role.ADMIN:
            raise ChamberSafetyError("Only the scheduling user or an administrator may cancel")
        group.status = "CANCELLED"
        if group._task is not None:
            group._task.cancel()
        self._audit(actor, "profile.group.cancel_schedule", "SUCCESS", detail=group_id)

    async def stop_group(self, session, csrf, group_id: str) -> list[str]:
        """Explicit user action: send each member chamber its own STOP."""
        actor = self._actor(session, csrf)
        with self._lock:
            group = self._groups.get(group_id)
        if group is None:
            raise ChamberSafetyError("No such group")
        errors = []
        for member in group.members:
            if member.status != "STARTED":
                continue
            try:
                execution = self._execution(member.chamber_id)
                runner = execution.runner
                if (runner is None or getattr(runner.snapshot, "run_id", None) != member.run_id
                        or runner.state.value in TERMINAL_STATES):
                    continue
                await asyncio.to_thread(execution.cancel, session, csrf)
            except Exception as exc:
                errors.append(f"{member.chamber_id}: {exc}")
        self._audit(actor, "profile.group.stop", "SUCCESS" if not errors else "PARTIAL",
                    detail=f"{group_id} {'; '.join(errors)}")
        return errors

    async def shutdown(self) -> None:
        """Server shutdown: cancel pending schedules (nothing starts after restart)."""
        with self._lock:
            groups = list(self._groups.values())
        for group in groups:
            if group.status == "SCHEDULED":
                group.status = "CANCELLED"
                group.error = "server shut down before the scheduled time"
            if group._task is not None and not group._task.done():
                group._task.cancel()
                try:
                    await group._task
                except (asyncio.CancelledError, Exception):
                    pass
