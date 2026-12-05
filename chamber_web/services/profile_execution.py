"""Server-owned profile execution behind browser authorization.

One ProfileRunner may own the configured chamber. Its task belongs to the
server, so closing or reloading a browser does not stop a run. Every browser
mutation re-authenticates the session and CSRF token. ProfileRunner separately
rejects non-simulated chamber identities before any mutation unless a
supervised physical context is configured.

In physical mode the service additionally requires a server-configured
supervised runtime (site-signed H02 permit, witness, pinned GUI/driver
revisions, supervisor liveness). Admission runs the full signed-permit
preflight against fresh G04 identity/health before any runner exists, and the
runner revalidates the permit before every dispatch tick; without a
supervised runtime, physical profile starts stay disabled.

Isolated-lab mode (``chamber_web.hil.lab_mode``) is the alternative physical
admission for a closed lab network: G08 authorization, G04 verified STOPPED
state, the run journal and every G06 runtime check still apply, but no signed
permit, witness, STOP-procedure confirmation or watchdog process is needed.
"""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

from chamber_web.domain.chamber import ChamberSafetyError, OperationState, ReadingQuality
from chamber_web.domain.profile import is_unapproved_automotive_template
from chamber_web.execution.profile_runner import (
    TERMINAL, Clock, EventSink, ExecutionSnapshot, ProfileRunner, RunParameters, RunState,
    SupervisedRun, step_budget,
)
from chamber_web.hil.lab_mode import (
    LAB_RUN_BINDING, OPERATIONAL_RUN_BINDING, LabMode, operational_watchdog_limits,
)
from chamber_web.hil.profile_admission import AdmissionDenied, preflight_physical_profile
from chamber_web.hil.supervised_profile import SupervisedProfileRuntime
from chamber_web.hil.supervision import SupervisionHost
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.security.auth import Role, SecurityStore
from chamber_web.security.guards import AuthorizedChamber, Permission, require_permission
from chamber_web.services.chamber_manager import ChamberManager

# One explicit physical STOP-procedure acknowledgement covers one operator
# shift; a new server start or a role/credential change always requires a new
# acknowledgement. It is process-local and never persisted or browser-supplied.
STOP_CONFIRMATION_TTL_S = 12 * 60 * 60


@dataclass(frozen=True)
class RunEventRow:
    sequence: int
    kind: str
    state: str
    step: int
    detail: str
    temperature_c: float | None


@dataclass(frozen=True)
class RunView:
    """Browser-safe projection; never includes credentials or lease tokens."""
    state: str | None
    active: bool
    run_id: str | None
    profile_id: str | None
    profile_name: str | None
    revision: int | None
    operator: str | None
    step: int
    total_steps: int
    target_c: float | None
    elapsed_s: float | None
    reason: str
    stop_latched: bool
    controller_state: str
    simulation: bool
    can_start: bool
    can_stop: bool
    can_pause: bool
    can_resume: bool
    events: tuple[RunEventRow, ...]
    supervised: bool = False
    stop_procedure_confirmed: bool = False
    lab: bool = False
    admin_override: bool = False
    # Seconds spent in the current scheduled step (display only).
    step_elapsed_s: float | None = None


def _current_step_elapsed(events, step_index: int) -> float | None:
    """Time in the current step from the run's own event clock (display only)."""
    if not events:
        return None
    started = None
    for event in reversed(events):
        if event.step_index != step_index:
            break
        started = event.monotonic_elapsed_s
    if started is None:
        return None
    return max(0.0, events[-1].monotonic_elapsed_s - started)


class ProfileExecutionService:
    def __init__(self, manager: ChamberManager, store: ProfileStore,
                 security: SecurityStore, chamber_id: str, *, simulation: bool,
                 sink_factory: Callable[[], EventSink | None] | None = None,
                 parameters: RunParameters | None = None,
                 clock: Clock | None = None,
                 start_blocker: Callable[[], str] | None = None,
                 supervised: SupervisedProfileRuntime | None = None,
                 manual_guard: AuthorizedChamber | None = None,
                 lab: LabMode | None = None,
                 operational_supervisor: Callable[[], SupervisionHost | None] | None = None):
        if chamber_id not in manager.configured_ids():
            raise ChamberSafetyError("Profile execution chamber is not configured")
        if type(simulation) is not bool:
            raise ValueError("Trusted simulation mode must be boolean")
        if supervised is not None and simulation:
            raise ValueError("Supervised physical configuration requires physical mode")
        if lab is not None and (simulation or supervised is not None):
            raise ValueError("Lab mode requires physical mode without an H02 permit")
        self._supervised = supervised
        self._lab = lab
        self._operational_supervisor = operational_supervisor
        self._manager = manager
        self._store = store
        self._security = security
        self._chamber_id = chamber_id
        self._simulation = simulation
        self._guard = AuthorizedChamber(manager, security)
        # Share G05's *server-owned* lease registry for an explicit Run Profile
        # handoff; never pass browser-supplied owner tokens to this service.
        self._manual_guard = manual_guard
        self._sink_factory = sink_factory
        self._parameters = parameters or RunParameters()
        if lab is not None:
            self._parameters = replace(
                self._parameters, measured_margin_c=lab.measured_margin_c)
        self._clock = clock
        self._start_blocker = start_blocker
        self._lock = threading.RLock()
        self._caller = threading.local()
        self._runner: ProfileRunner | None = None
        self._started_at: float | None = None
        self._task: asyncio.Task | None = None
        # Explicit operator acknowledgement of the physical STOP procedure,
        # per authenticated username and bounded to one shift. This is a live
        # admission input, never derived from the launch-time HIL ack.
        self._stop_confirmed: dict[str, float] = {}

    @property
    def chamber_id(self) -> str:
        return self._chamber_id

    @property
    def store(self) -> ProfileStore:
        """This chamber's profile library (read/copy only; revisions are immutable)."""
        return self._store

    @property
    def runner(self) -> ProfileRunner | None:
        with self._lock:
            return self._runner

    def _authorize(self, action: str, chamber_id: str) -> str:
        session, csrf = getattr(self._caller, "tokens", (None, None))
        return self._guard.authorize(
            session, csrf, Permission.PROFILE_RUN, chamber_id=chamber_id,
        ).username

    def _preauthorize(self, session: str | None, csrf: str | None):
        # Authorize before inspecting active-run state, then ProfileRunner
        # rechecks at its mutation boundary while the caller context is set.
        return self._guard.authorize(
            session, csrf, Permission.PROFILE_RUN, chamber_id=self._chamber_id,
        )

    def _as_caller(self, session: str | None, csrf: str | None, call: Callable):
        self._caller.tokens = (session, csrf)
        try:
            return call()
        finally:
            self._caller.tokens = (None, None)

    def _active_runner(self) -> ProfileRunner:
        runner = self.runner
        if runner is None or runner.state is None or runner.state in TERMINAL:
            raise ChamberSafetyError("No active profile run")
        return runner

    def _blocked_reason(self) -> str:
        """Fail-closed composition blocker, e.g. an unavailable run journal."""
        if self._start_blocker is None:
            return ""
        try:
            return self._start_blocker()
        except Exception:
            return "Run journal unavailable"

    def stop_procedure_confirmed(self, username: str) -> bool:
        """True only for a live, unexpired explicit acknowledgement."""
        if self._simulation or self._supervised is None or not username:
            return False
        with self._lock:
            expiry = self._stop_confirmed.get(username)
            if expiry is None:
                return False
            if time.monotonic() >= expiry:
                self._stop_confirmed.pop(username, None)
                return False
            return True

    def confirm_physical_stop_procedure(self, session: str | None,
                                        csrf: str | None) -> None:
        """Record that this operator has read and can perform the STOP procedure.

        This is a separate, audited human act: the launch-time HIL
        acknowledgement only admits physical I/O, it does not prove that the
        person at the chamber knows how to stop it. Web STOP is not an
        emergency stop; the chamber's own controls remain primary.
        """
        actor = self._guard.authorize(
            session, csrf, Permission.PROFILE_RUN, chamber_id=self._chamber_id)
        if self._simulation or self._supervised is None:
            raise ChamberSafetyError(
                "Physical STOP procedure confirmation applies only to a "
                "supervised physical deployment")
        with self._lock:
            self._stop_confirmed[actor.username] = (
                time.monotonic() + STOP_CONFIRMATION_TTL_S)
        self._security.audit(
            actor, "profile.stop_procedure", "SUCCESS", self._chamber_id)

    def _admit_supervised(self, actor, profile_id: str,
                          revision: int) -> SupervisedRun:
        """Fail-closed H02 admission against the server-owned signed permit."""
        supervised = self._supervised
        assert supervised is not None
        if not self.stop_procedure_confirmed(actor.username):
            self._security.audit(
                actor, "profile.stop_procedure", "DENIED", self._chamber_id)
            raise AdmissionDenied(
                "Confirm the physical STOP procedure before starting a "
                "supervised physical run")
        if supervised.supervision is None:
            raise AdmissionDenied(
                "H02-C independent supervisor is not configured; "
                "physical profile execution is disabled")
        record = self._store.get_revision(
            self._chamber_id, profile_id, revision=revision,
        )
        profile = record.profile
        mutations = any(
            step.digital_outputs or step.compressed_air != "UNCHANGED" or
            step.dryer != "UNCHANGED" or step.ramp_up_c_per_min is not None or
            step.ramp_down_c_per_min is not None
            for step in profile.steps
        )
        steps = tuple(step for step in profile.steps if step.enabled)
        if not steps:
            raise ChamberSafetyError("Profile has no enabled steps")
        budgets = tuple(step_budget(step, self._parameters) for step in steps)
        planned = sum(budgets) * profile.repeat_count + 30
        health = self._manager.health(self._chamber_id)
        status = self._manager.status(self._chamber_id)
        live = supervised.live_checks(
            authenticated_authorized=actor.role in (Role.ADMIN, Role.OPERATOR),
            connected=health.connected,
            verified_stopped=health.state == "VERIFIED_STOPPED",
            no_stop_latch=not health.stop_latched,
            recording_healthy=not self._blocked_reason(),
            physical_stop_confirmed=self.stop_procedure_confirmed(actor.username),
        )
        permit_sha = preflight_physical_profile(
            supervised.permit.envelope,
            trusted_site_public_key=supervised.permit.public_key,
            live=live, identity=status.identity,
            profile_id=profile_id, profile_sha256=record.sha256,
            gui_commit=supervised.gui_commit, driver_commit=supervised.driver_commit,
            operator=actor.username, witness=supervised.witness,
            targets_c=tuple(float(step.target_temperature_c) for step in steps),
            step_budgets_s=budgets, planned_run_budget_s=planned,
            has_outputs_or_gradient_mutations=bool(mutations),
        )
        if permit_sha != supervised.permit.sha256:
            raise AdmissionDenied("H02 permit changed during admission")
        return SupervisedRun(
            permit_sha256=permit_sha, operator=actor.username,
            revalidate=supervised.permit.revalidate,
            supervisor_alive=supervised.supervision.alive,
        )

    def _operational_watchdog_alive(self) -> bool:
        """Never treat an absent, faulted or latched supervisor as approval."""
        if self._lab is None or not self._lab.independent_watchdog:
            return True
        host = self._operational_supervisor() if self._operational_supervisor else None
        return host is not None and host.alive()

    def _admit_lab(self, actor) -> SupervisedRun:
        """Physical admission; Operational Mode also requires a live watchdog."""
        assert self._lab is not None
        if not self._operational_watchdog_alive():
            raise ChamberSafetyError("Operational independent watchdog unavailable")
        host = (self._operational_supervisor() if self._lab.independent_watchdog
                and self._operational_supervisor else None)
        self._security.audit(
            actor, "profile.operational_admission" if host is not None
            else "profile.lab_admission", "SUCCESS", self._chamber_id)
        return SupervisedRun(
            permit_sha256=(OPERATIONAL_RUN_BINDING if host is not None
                           else LAB_RUN_BINDING),
            operator=actor.username,
            revalidate=lambda: None,
            supervisor_alive=host.alive if host is not None else None,
            allow_gradients=self._lab.gradients,
            # The administrative implicit lease takeover is intentionally
            # restricted to Isolated Lab. Operational profiles must respect
            # the currently authenticated manual operator ownership.
            admin_override=actor.role is Role.ADMIN and not self._lab.independent_watchdog,
        )

    def _supervision_state(self, runner: ProfileRunner) -> dict:
        """Live H02/Operational watchdog heartbeat, derived only from G04/G07."""
        supervised = self._supervised
        if supervised is None and not (self._lab and self._lab.independent_watchdog):
            raise ChamberSafetyError("No supervised physical operating context")
        state = runner.supervision_state()
        health = self._manager.health(self._chamber_id)
        # No device I/O here: this runs on the watchdog heartbeat thread, and a
        # read queued behind a slow command delayed heartbeats past
        # supervisor_heartbeat_s ("Supervisor heartbeat lost", aborting a good
        # run). The runner and dashboard keep the reading fresh; its age is
        # computed below from sampled_at_utc, so a stale reading still faults.
        latest = getattr(self._manager, "latest_status", None)
        status = (latest(self._chamber_id) if latest is not None
                  else self._manager.status(self._chamber_id))
        if status is None:
            raise ChamberSafetyError("No verified chamber reading for supervision yet")
        sampled = getattr(status, "sampled_at_utc", None)
        age = None
        if sampled is not None and getattr(sampled, "tzinfo", None) is not None:
            age = (datetime.now(timezone.utc) - sampled).total_seconds()
        measured = status.measured_temperature_c
        if supervised is not None:
            envelope = supervised.permit.data
            readback_deadline = supervised.permit.watchdog.readback_deadline_s
            margin = 0.0
        else:
            caps = self._manager.capabilities(self._chamber_id)
            envelope = {
                "temperature_min_c": caps.temperature_min_c,
                "temperature_max_c": caps.temperature_max_c,
            }
            readback_deadline = operational_watchdog_limits().readback_deadline_s
            margin = self._lab.measured_margin_c
        state.update({
            "generation": health.generation,
            "telemetry_age_s": age,
            "owner_ok": bool(health.connected and not health.stop_latched),
            "recorder_ok": not self._blocked_reason(),
            "stop_verified": bool(
                health.state == "VERIFIED_STOPPED" and
                status.quality is ReadingQuality.GOOD and
                status.operation_state is OperationState.STOPPED and
                age is not None and
                0 <= age <= readback_deadline
            ),
            "temp_ok": bool(
                status.quality is ReadingQuality.GOOD and measured is not None and
                float(envelope["temperature_min_c"]) - margin <= measured <=
                float(envelope["temperature_max_c"]) + margin),
        })
        return state

    def _arm_supervision(self, runner: ProfileRunner,
                         snapshot: ExecutionSnapshot) -> None:
        runtime = self._supervised
        host = (runtime.supervision if runtime is not None else
                self._operational_supervisor() if self._operational_supervisor else None)
        if host is None or not host.alive():
            raise ChamberSafetyError("Independent watchdog unavailable before RUN_ARM")
        binding = (runtime.permit.sha256 if runtime is not None
                   else OPERATIONAL_RUN_BINDING)
        host.arm_run(
            run_id=snapshot.run_id, permit_sha256=binding,
            generation=snapshot.controller_generation, manager=self._manager,
            state_provider=lambda: self._supervision_state(runner),
            fault_notify=runner.notify_supervisor_fault,
        )

    def _abort_unstarted(self, runner: ProfileRunner, reason: str) -> None:
        """Bounded STOP + UNKNOWN for a runner whose supervision arm failed."""
        runner.notify_supervisor_fault(reason)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and runner.state not in TERMINAL:
            runner.advance()
            time.sleep(0.02)

    def _lab_restart_recoverable(self, health) -> bool:
        """Lab mode may clear a restart fence on an explicit Run Profile.

        A previous process leaves the durable lease uncertain, so a freshly
        connected chamber is reported as UNKNOWN with the STOP fence latched.
        Repeated physical restarts must not require a separate Admin click.
        Recovery is still conditional on G04's independent fresh, GOOD,
        STOPPED read; a FAULT, RUNNING or disconnected chamber never qualifies.
        """
        return (self._lab is not None and
                health.connected and
                health.state == "UNKNOWN" and
                health.stop_latched)

    def _prepare_operator_profile_start(
        self, session: str | None, csrf: str | None, actor,
    ) -> None:
        """Recover only verified STOP and surrender only the caller's idle lease.

        This is called on explicit Run Profile after PROFILE_RUN authorization
        and journal preflight, not by UI refresh or passive background polling.
        An unverified/FAULT stop is never cleared; all admission checks in
        G06 and the optional H02 signed preflight still apply separately.
        """
        admin_override = (
            self._lab is not None and not self._lab.independent_watchdog and
            actor.role is Role.ADMIN)
        if admin_override:
            # ADMIN may take over a foreign manual lease only AFTER proving
            # fresh STOPPED state. The role cannot adopt RUNNING or bypass an
            # UNKNOWN/FAULT restart fence. Reconcile the latter separately.
            health = self._manager.health(self._chamber_id)
            if not health.connected or (
                    health.state != "VERIFIED_STOPPED" and
                    not self._lab_restart_recoverable(health)):
                raise ChamberSafetyError(
                    "Admin profile takeover requires a stopped, connected chamber")
            if health.stop_latched:
                self._security.audit(
                    actor, "profile.stop_rearm", "INTENT", self._chamber_id)
                try:
                    self._manager.reconcile_stop(self._chamber_id)
                except BaseException as exc:
                    self._security.audit(
                        actor, "profile.stop_rearm", "FAILED",
                        self._chamber_id, type(exc).__name__)
                    raise
                self._security.audit(
                    actor, "profile.stop_rearm", "SUCCESS", self._chamber_id)
            status = self._manager.status(self._chamber_id)
            health = self._manager.health(self._chamber_id)
            if (health.state != "VERIFIED_STOPPED" or health.stop_latched or
                    not health.connected or
                    status.quality is not ReadingQuality.GOOD or
                    status.operation_state is not OperationState.STOPPED):
                raise ChamberSafetyError(
                    "Admin profile takeover requires fresh GOOD/STOPPED readback")
            self._security.audit(
                actor, "profile.admin_override", "INTENT", self._chamber_id)
            try:
                if self._manual_guard is not None:
                    self._manual_guard.admin_forget_manual_lease(
                        session, csrf, self._chamber_id)
                # G04 double-checks fresh readback, generation, STOP and lease
                # before invalidating the previous manual owner token.
                self._manager.admin_override(self._chamber_id)
            except BaseException as exc:
                self._security.audit(
                    actor, "profile.admin_override", "FAILED",
                    self._chamber_id, type(exc).__name__)
                raise
            self._security.audit(
                actor, "profile.admin_override", "SUCCESS", self._chamber_id)
            return
        guard = self._manual_guard
        if guard is not None:
            owner, mine = guard.ownership_view(session, self._chamber_id)
            if owner is not None and not mine:
                raise ChamberSafetyError(
                    "Chamber control is held by another operator")
        health = self._manager.health(self._chamber_id)
        restart_recovery = self._lab_restart_recoverable(health)
        if not health.connected or (
                health.state != "VERIFIED_STOPPED" and not restart_recovery):
            raise ChamberSafetyError(
                "Stop the chamber and verify STOPPED status before running a profile")
        if health.stop_latched:
            self._security.audit(
                actor, "profile.stop_rearm", "INTENT", self._chamber_id)
            try:
                # G04 performs independent GOOD/STOPPED readback, durable
                # lease generation checks and restart-uncertainty validation.
                self._manager.reconcile_stop(self._chamber_id)
            except BaseException as exc:
                self._security.audit(
                    actor, "profile.stop_rearm", "FAILED",
                    self._chamber_id, type(exc).__name__)
                raise
            self._security.audit(
                actor, "profile.stop_rearm", "SUCCESS", self._chamber_id)
            health = self._manager.health(self._chamber_id)
            if health.state != "VERIFIED_STOPPED" or health.stop_latched:
                raise ChamberSafetyError(
                    "STOP reconciliation did not verify a fresh STOPPED chamber")
        if guard is not None:
            health = self._manager.health(self._chamber_id)
            guard.release_stopped_manual_lease_for_profile(
                session, csrf, self._chamber_id,
                expected_generation=health.generation)

    def start(self, session: str | None, csrf: str | None,
              profile_id: str, revision: int) -> ExecutionSnapshot:
        """Authorize and prepare an exact saved revision; call off the event loop."""
        actor = self._preauthorize(session, csrf)
        if not self._operational_watchdog_alive():
            raise ChamberSafetyError("Operational independent watchdog unavailable")
        if not self._simulation and self._supervised is None and self._lab is None:
            raise ChamberSafetyError("Profile execution is disabled outside simulation")
        blocker = self._blocked_reason()
        if blocker:
            raise ChamberSafetyError(blocker)
        if type(revision) is not int or revision < 1:
            raise ValueError("Choose a saved revision")
        with self._lock:
            previous = self._runner
            if (previous is not None and previous.state is not None and
                    previous.state not in TERMINAL):
                raise ChamberSafetyError("A profile run is already active")
            # A missing or invalid saved revision must not release a manual
            # owner or clear any safety fence as a side effect.
            selected = self._store.get_revision(
                self._chamber_id, profile_id, revision=revision)
            if is_unapproved_automotive_template(selected.profile):
                raise ChamberSafetyError(
                    "Unapproved automotive research candidate: execution prohibited")
            self._prepare_operator_profile_start(session, csrf, actor)
            # Physical admission still enforces signed, revision-bound H02
            # permit, live independent watchdog, witness and site envelopes.
            supervised = (None if self._simulation else
                          self._admit_lab(actor) if self._lab is not None else
                          self._admit_supervised(actor, profile_id, revision))
            runner = ProfileRunner(
                self._manager, self._store, authorize=self._authorize,
                sink=self._sink_factory() if self._sink_factory else None,
                clock=self._clock, supervised=supervised,
            )
            try:
                snapshot = self._as_caller(session, csrf, lambda: runner.start(
                    self._chamber_id, profile_id, revision=revision,
                    parameters=self._parameters,
                ))
                if supervised is not None and (
                        self._lab is None or self._lab.independent_watchdog):
                    try:
                        self._arm_supervision(runner, snapshot)
                    except Exception:
                        self._abort_unstarted(
                            runner, "supervision arming failed")
                        raise
            except BaseException:
                runner.close()
                raise
            if previous is not None:
                previous.close()
            self._runner = runner
            self._started_at = time.monotonic()
            return snapshot

    async def start_async(self, session: str | None, csrf: str | None,
                          profile_id: str, revision: int) -> ExecutionSnapshot:
        snapshot = await asyncio.to_thread(
            self.start, session, csrf, profile_id, revision,
        )
        runner = self.runner
        assert runner is not None
        self._task = asyncio.get_running_loop().create_task(
            runner.run_until_terminal(), name="profile-run-" + snapshot.run_id,
        )
        return snapshot

    def cancel(self, session: str | None, csrf: str | None) -> None:
        """Any PROFILE_RUN user may request STOP; lease ownership is not required."""
        self._preauthorize(session, csrf)
        runner = self._active_runner()
        self._as_caller(session, csrf, lambda: runner.cancel(self._chamber_id))

    def pause(self, session: str | None, csrf: str | None) -> None:
        self._preauthorize(session, csrf)
        runner = self._active_runner()
        self._as_caller(session, csrf, lambda: runner.pause(self._chamber_id))

    def resume(self, session: str | None, csrf: str | None) -> None:
        self._preauthorize(session, csrf)
        runner = self._active_runner()
        self._as_caller(session, csrf, lambda: runner.resume(self._chamber_id))

    def view(self, session: str | None) -> RunView:
        """Return cached controller/run state; passive refresh never renews a session."""
        actor = self._security.authenticate(session, touch=False)
        require_permission(actor, Permission.READ)
        blocker = self._blocked_reason()
        health = self._manager.health(self._chamber_id)
        with self._lock:
            runner, started_at = self._runner, self._started_at
        may_run = actor.role in (Role.ADMIN, Role.OPERATOR)
        admin_override = (self._lab is not None and
                          not self._lab.independent_watchdog and actor.role is Role.ADMIN)
        manual_available = True
        if self._manual_guard is not None and not admin_override:
            manual_owner, mine = self._manual_guard.ownership_view(
                session, self._chamber_id)
            manual_available = manual_owner is None or mine
        state = runner.state if runner is not None else None
        active = state is not None and state not in TERMINAL
        snapshot = runner.snapshot if runner is not None else None
        step, total = runner.progress if runner is not None else (0, 0)
        target = None
        if snapshot is not None and total:
            steps = snapshot.steps * snapshot.repeat_count
            target = float(steps[min(step, total - 1)].target_temperature_c)
        events = tuple(
            RunEventRow(
                event.sequence, event.kind, event.state.value,
                event.step_index + 1, event.detail, event.temperature_c,
            )
            for event in (runner.events[-50:] if runner is not None else ())
            if event.kind != "SAMPLE"
        )
        step_elapsed = (_current_step_elapsed(runner.events, step)
                        if runner is not None and active else None)
        mine = snapshot is not None and snapshot.operator_id == actor.username
        stop_confirmed = self.stop_procedure_confirmed(actor.username)
        lab_restart_ready = self._lab_restart_recoverable(health)
        return RunView(
            state.value if state is not None else None, active,
            snapshot.run_id if snapshot else None,
            snapshot.profile_id if snapshot else None,
            snapshot.profile_name if snapshot else None,
            snapshot.revision if snapshot else None,
            snapshot.operator_id if snapshot else None,
            min(step + 1, total), total, target,
            (time.monotonic() - started_at) if started_at is not None and snapshot else None,
            blocker if blocker and not active else (runner.reason if runner is not None else ""),
            health.stop_latched, health.state, self._simulation,
            may_run and (admin_override or manual_available) and (
                self._simulation or (
                    self._lab is not None and self._operational_watchdog_alive()) or (
                    stop_confirmed and
                    self._supervised is not None and
                    self._supervised.supervision is not None and
                    self._supervised.supervision.alive())) and
            not blocker and not active and health.connected and
            (health.state == "VERIFIED_STOPPED" or lab_restart_ready),
            may_run and active and state is not RunState.STOP_REQUESTED,
            may_run and mine and state in (
                RunState.REACHING, RunState.STABILIZING, RunState.DWELLING,
            ),
            may_run and mine and state is RunState.PAUSED,
            events,
            self._supervised is not None,
            stop_confirmed,
            self._lab is not None,
            admin_override,
            step_elapsed,
        )

    async def shutdown(self) -> None:
        """On server shutdown, let the active runner own one durable STOP."""
        runner = self.runner
        if runner is not None and runner.state is not None and runner.state not in TERMINAL:
            await asyncio.to_thread(runner.request_shutdown_stop, self._chamber_id)
        task = self._task
        if runner is not None and runner.state not in TERMINAL:
            waitable = task if task is not None and not task.done() else runner.run_until_terminal()
            try:
                await asyncio.wait_for(asyncio.shield(waitable), timeout=10)
            except (asyncio.TimeoutError, Exception):
                if task is not None and not task.done():
                    task.cancel()
        runner = self.runner
        if runner is not None and (runner.state is None or runner.state in TERMINAL):
            runner.close()
