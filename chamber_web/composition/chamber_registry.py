"""MC-04: the set of chambers this server controls, changeable while running.

Sources, in order:

1. **environment** — a complete ``CHAMBER_HIL_*`` process configuration (scripts,
   hardware tests). Pinned: it cannot be removed from the browser, and an
   invalid environment still refuses server start exactly as before.
2. **catalogue** — ``chambers.json`` maintained from the Chambers page (or a
   migrated legacy ``chamber_settings.json``). A broken entry or an
   unreachable chamber is shown as offline and never stops the server or the
   other chambers.
3. **default** — one simulator (``demo-chamber``) on a fresh installation with
   nothing configured. It is never substituted for a configured chamber: when
   every configured chamber is offline (or the catalogue is unreadable) the
   server still starts, shows each chamber OFFLINE with its reason and refuses
   control until an administrator retries or fixes it.

Add/remove/retry/reconnect are ADMIN actions with password re-authentication and an
audit record. Removal never silently abandons an energized chamber: it is
refused during a profile run and requires STOP plus a fresh GOOD STOPPED
readback first.
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping

from chamber_web.adapters.registry import AdapterRegistry, default_adapter_registry
from chamber_web.domain.chamber import (
    ChamberSafetyError, OperationState, ReadingQuality,
)
from chamber_web.hil.chamber_catalog import catalog_path, load_catalog, save_catalog
from chamber_web.hil.chamber_settings import (
    _HIL_ENV_KEYS, ChamberSettings, effective_hil_environment, settings_path,
)
from chamber_web.composition.chamber_runtime import ChamberRuntime, chamber_environment
from chamber_web.hil.lan_setting import (
    ENV_ALLOW_LAN, effective_allow_lan, env_locked_off, lan_setting_path, save_allow_lan,
)
from chamber_web.services.ownership import max_chambers_per_process

DEFAULT_SIMULATOR_ID = "demo-chamber"
DUPLICATE_ERROR = "Duplicate chamber id; entry ignored"


@dataclass
class ChamberSlot:
    chamber_id: str
    adapter_key: str
    label: str
    source: str  # environment | catalogue | default
    settings: ChamberSettings | None
    runtime: ChamberRuntime | None = None
    error: str = ""
    # Loaded from the legacy single-chamber file: keeps that file's precedence
    # whenever this chamber is rebuilt.
    migrated: bool = False

    @property
    def removable(self) -> bool:
        return self.source != "environment"

    @property
    def online(self) -> bool:
        return self.runtime is not None and not self.error

    @property
    def recoverable(self) -> bool:
        """Offline and able to be rebuilt (a duplicate entry never is)."""
        return not self.online and (
            self.settings is not None or self.source == "environment"
        ) and self.error != DUPLICATE_ERROR


class ChamberRegistry:
    def __init__(self, *, security, deployment_policy, process_env: Mapping[str, str],
                 adapters: AdapterRegistry | None = None,
                 catalogue: Path | None = None, legacy_settings: Path | None = None,
                 runtime_options: dict | None = None,
                 security_provider: Callable | None = None,
                 lan_setting: Path | None = None):
        self._security = security
        self._security_provider = security_provider or (lambda: self._security)
        self._policy = deployment_policy
        self._process_env = dict(process_env)
        self._adapters = adapters or default_adapter_registry()
        self._catalogue_path = catalogue
        self._legacy_path = legacy_settings
        # Kept next to the chamber catalogue (both live in the security directory).
        self._lan_setting_path = lan_setting or (
            catalogue.parent / "server_settings.json" if catalogue else None)
        self._options = dict(runtime_options or {})
        self._lock = threading.RLock()
        self._mutation = asyncio.Lock()
        self._slots: dict[str, ChamberSlot] = {}
        self._catalogue_error = ""
        self._started = False
        self._load()

    # --- construction --------------------------------------------------------
    def _build(self, slot: ChamberSlot, env: Mapping[str, str], *, connect: bool) -> ChamberRuntime:
        # The LAN switch is read at every build so an Admin change applies to
        # the next add/reconnect without a server restart.
        process_env = {**self._process_env, ENV_ALLOW_LAN: self._allow_lan_value()}
        return ChamberRuntime.build(
            adapter_key=slot.adapter_key, chamber_id=slot.chamber_id, env=env,
            process_env=process_env, security=self._security_provider(),
            deployment_policy=self._policy, label=slot.label, source=slot.source,
            removable=slot.removable, adapters=self._adapters, connect=connect,
            **self._options)

    def _entry_env(self, settings: ChamberSettings, *, migrated: bool) -> Mapping[str, str]:
        if migrated:
            # Legacy single-chamber file: keep its exact historical precedence
            # (explicit CHAMBER_H02_*/CHAMBER_LAB_* process variables win).
            env, _ = effective_hil_environment(self._process_env, self._legacy_path)
            return env
        return chamber_environment(self._process_env, {
            **settings.hil_environment(), **settings.h02_environment(),
            **settings.lab_environment(), **settings.adapter_environment()})

    def _load(self) -> None:
        env_chamber = any(self._process_env.get(k, "").strip() for k in _HIL_ENV_KEYS)
        if env_chamber:
            slot = ChamberSlot(
                self._process_env.get("CHAMBER_HIL_CHAMBER_ID", "").strip() or "hil-votsch",
                "votsch", "", "environment", None)
            # Explicit operator environment: invalid still refuses start.
            runtime = self._build(slot, self._process_env, connect=True)
            slot.chamber_id, slot.runtime = runtime.chamber_id, runtime
            slot.label = runtime.label
            self._slots[slot.chamber_id] = slot
        try:
            entries, migrated = load_catalog(
                self._catalogue_path or catalog_path(),
                legacy_path=self._legacy_path or settings_path())
            if env_chamber and migrated:
                # As before: process CHAMBER_HIL_* wins over the legacy file.
                entries, migrated = [], False
        except ChamberSafetyError as exc:
            entries, migrated = [], False
            self._catalogue_error = str(exc)
        for settings in entries:
            self._add_loaded(settings, migrated=migrated)
        if not self._slots and not self._catalogue_error:
            # Fresh installation (nothing configured): the clearly labelled
            # simulator keeps the server usable. A configured chamber that is
            # offline is never replaced by a simulator; it stays OFFLINE.
            settings = ChamberSettings(chamber_type="simulator",
                                       chamber_id=DEFAULT_SIMULATOR_ID,
                                       label="Simulator")
            slot = ChamberSlot(DEFAULT_SIMULATOR_ID, "simulator", "Simulator",
                               "default", settings)
            slot.runtime = self._build(slot, self._entry_env(settings, migrated=False),
                                       connect=True)
            self._slots[slot.chamber_id] = slot

    def _add_loaded(self, settings: ChamberSettings, *, migrated: bool) -> None:
        slot = ChamberSlot(settings.chamber_id, settings.chamber_type,
                           settings.label or settings.chamber_id, "catalogue", settings)
        if slot.chamber_id in self._slots:
            slot.error = DUPLICATE_ERROR
            self._slots[f"{slot.chamber_id}~dup{len(self._slots)}"] = slot
            return
        slot.migrated = migrated
        self._slots[slot.chamber_id] = slot
        try:
            settings.validate()
            self._check_unique(settings, ignore=slot.chamber_id)
            slot.runtime = self._build(slot, self._entry_env(settings, migrated=migrated),
                                       connect=True)
        except Exception as exc:  # isolate: this chamber only
            slot.runtime = None
            slot.error = f"{type(exc).__name__}: {exc}"

    def _check_unique(self, settings: ChamberSettings, *, ignore: str | None = None) -> None:
        for other in self.slots():
            if other.chamber_id == ignore:
                continue
            if other.chamber_id == settings.chamber_id:
                raise ChamberSafetyError(f"Chamber id {settings.chamber_id!r} is already used")
            hil = other.runtime.hil if other.runtime is not None else None
            if settings.is_simulated:
                if settings.chamber_type == "votsch-simulator":
                    other_settings = other.settings
                    if (other_settings is not None
                            and other_settings.chamber_type == "votsch-simulator"
                            and other_settings.address == settings.address
                            and other_settings.simulator_port == settings.simulator_port):
                        raise ChamberSafetyError(
                            f"Simulator endpoint {settings.address}:{settings.simulator_port} "
                            f"is already used by chamber {other.chamber_id!r}")
                continue
            address = hil.address if hil else (other.settings.address if other.settings else "")
            serial = hil.expected_serial if hil else (
                other.settings.expected_serial if other.settings else "")
            if address and address == settings.address:
                raise ChamberSafetyError(
                    f"Chamber {other.chamber_id!r} already uses address {address}")
            if serial and serial == settings.expected_serial:
                raise ChamberSafetyError(
                    f"Chamber {other.chamber_id!r} already uses serial {serial}")

    # --- read API --------------------------------------------------------------
    def slots(self) -> tuple[ChamberSlot, ...]:
        with self._lock:
            return tuple(self._slots.values())

    def online(self) -> tuple[ChamberRuntime, ...]:
        return tuple(s.runtime for s in self.slots() if s.online)

    @property
    def adapters(self) -> AdapterRegistry:
        return self._adapters

    @property
    def catalogue_error(self) -> str:
        return self._catalogue_error

    @property
    def any_online(self) -> bool:
        return any(slot.online for slot in self.slots())

    def offline_summary(self) -> str:
        """Why no chamber can be controlled; empty while one is online."""
        if self.any_online:
            return ""
        if self._catalogue_error:
            return f"Chamber catalogue problem: {self._catalogue_error}"
        reasons = [f"{s.label or s.chamber_id}: {s.error or 'not connected'}"
                   for s in self.slots()]
        return "No chamber is online. " + "; ".join(reasons)

    def default_id(self) -> str:
        """First online chamber; else the first configured one (offline); else ''."""
        online = self.online()
        if online:
            return online[0].chamber_id
        slots = self.slots()
        return slots[0].chamber_id if slots else ""

    def has(self, chamber_id: str) -> bool:
        with self._lock:
            slot = self._slots.get(chamber_id)
        return slot is not None and slot.online

    def get(self, chamber_id: str) -> ChamberRuntime:
        with self._lock:
            slot = self._slots.get(chamber_id)
        if slot is None:
            raise ChamberSafetyError(f"Chamber {chamber_id!r} is not configured")
        if not slot.online:
            raise ChamberSafetyError(
                f"Chamber {chamber_id!r} is offline: {slot.error or 'not connected'}")
        return slot.runtime

    def slot(self, chamber_id: str) -> ChamberSlot:
        with self._lock:
            slot = self._slots.get(chamber_id)
        if slot is None:
            raise ChamberSafetyError(f"Chamber {chamber_id!r} is not configured")
        return slot

    # --- lifecycle --------------------------------------------------------------
    async def start_all(self) -> None:
        self._started = True
        for slot in self.slots():
            await self._start_slot(slot)

    async def _start_slot(self, slot: ChamberSlot, *, strict: bool = True) -> None:
        if slot.runtime is None or not self._started:
            return
        try:
            await slot.runtime.start()
        except Exception as exc:
            slot.error = f"Start failed: {type(exc).__name__}: {exc}"
            if strict and slot.source == "environment":
                raise  # server start refuses; later recovery only reports

    async def close_all(self) -> None:
        for slot in reversed(self.slots()):
            if slot.runtime is not None:
                try:
                    await slot.runtime.close()
                except Exception:
                    pass  # best effort; each controller keeps its fenced lease

    # --- LAN switch for physical chambers ----------------------------------------
    def _allow_lan_value(self) -> str:
        return effective_allow_lan(self._process_env, self._lan_setting_path or lan_setting_path())

    @property
    def lan_allowed(self) -> bool:
        return self._allow_lan_value() == "1"

    @property
    def lan_locked(self) -> bool:
        """True when the server was started with CHAMBER_HIL_ALLOW_LAN=0."""
        return env_locked_off(self._process_env)

    @property
    def lan_relevant(self) -> bool:
        return bool(getattr(self._policy, "is_lan", False))

    async def set_allow_lan(self, session, csrf, password: str, allow: bool) -> None:
        """ADMIN: allow/refuse physical chambers over LAN. Applies to the next
        add or reconnect; already-connected chambers are not disconnected."""
        admin = self._admin(session, csrf, password)
        async with self._mutation:
            try:
                if self.lan_locked and allow:
                    raise ChamberSafetyError(
                        "Locked off by the server start setting CHAMBER_HIL_ALLOW_LAN=0")
                await asyncio.to_thread(
                    save_allow_lan, bool(allow), admin.username,
                    self._lan_setting_path or lan_setting_path())
            except Exception as exc:
                self._audit(admin, "server.allow_lan", "DENIED", detail=str(exc))
                raise
            self._audit(admin, "server.allow_lan", "SUCCESS",
                        detail="allowed" if allow else "refused")

    # --- administration -----------------------------------------------------------
    def _persist(self) -> None:
        entries = [s.settings for s in self.slots()
                   if s.source in ("catalogue", "default") and s.settings is not None
                   and "~dup" not in s.chamber_id]
        save_catalog(entries, self._catalogue_path or catalog_path())
        with self._lock:
            for slot in self._slots.values():
                if slot.source == "default":
                    slot.source = "catalogue"

    def _admin(self, session, csrf, password):
        return self._security_provider().reauthenticate_admin(session, csrf, password)

    def _audit(self, admin, action, result, chamber_id=None, detail=""):
        self._security_provider().audit(admin, action, result,
                                        chamber_id=chamber_id, detail=detail)

    async def add(self, session, csrf, password: str, settings: ChamberSettings) -> ChamberSlot:
        """Validate, save and connect a new chamber. Invalid input is never saved."""
        admin = self._admin(session, csrf, password)
        async with self._mutation:
            try:
                if self._catalogue_error:
                    raise ChamberSafetyError(
                        "Chamber catalogue is unreadable; fix it before adding chambers")
                settings.validate()
                self._check_unique(settings)
                if len([s for s in self.slots() if s.runtime is not None]) >= max_chambers_per_process():
                    raise ChamberSafetyError(
                        f"At most {max_chambers_per_process()} chambers (CHAMBER_MAX_CHAMBERS)")
                stamped = replace(settings, label=settings.label.strip(),
                                  saved_by=admin.username)
                slot = ChamberSlot(stamped.chamber_id, stamped.chamber_type,
                                   stamped.label or stamped.chamber_id, "catalogue", stamped)
                env = self._entry_env(stamped, migrated=False)
                # Rules only (no device I/O): a refusal leaves nothing saved.
                probe = await asyncio.to_thread(self._build, slot, env, connect=False)
                slot.chamber_id = probe.chamber_id
            except Exception as exc:
                self._audit(admin, "chamber.add", "DENIED",
                            chamber_id=getattr(settings, "chamber_id", None), detail=str(exc))
                raise
            with self._lock:
                self._slots[slot.chamber_id] = slot
            self._persist()
            self._audit(admin, "chamber.add", "SUCCESS", chamber_id=slot.chamber_id,
                        detail=f"{slot.adapter_key} {slot.label}")
            await self._connect_slot(slot, env)
            return slot

    async def _connect_slot(self, slot: ChamberSlot, env) -> None:
        try:
            slot.runtime = await asyncio.to_thread(self._build, slot, env, connect=True)
            slot.error = ""
        except Exception as exc:
            slot.runtime = None
            slot.error = f"{type(exc).__name__}: {exc}"
            return
        await self._start_slot(slot, strict=False)

    async def retry(self, session, csrf, password: str, chamber_id: str) -> ChamberSlot:
        """ADMIN: connect an offline chamber. An online chamber is left alone."""
        admin = self._admin(session, csrf, password)
        async with self._mutation:
            slot = self.slot(chamber_id)
            if not slot.recoverable:
                return slot
            return await self._rebuild(admin, "chamber.retry", slot)

    @staticmethod
    def needs_recovery(slot: ChamberSlot) -> str:
        """Why an online chamber's controller needs rebuilding; empty if it does not."""
        if not slot.online:
            return ""
        try:
            health = slot.runtime.manager.health(slot.chamber_id)
        except Exception:
            return "Controller health unavailable"
        if health.connected and health.state not in ("UNKNOWN", "FAULT", "DISCONNECTED"):
            return ""  # healthy, or a STOP is still being verified
        return f"Controller: {health.state}" + (
            f" — {health.reason}" if health.reason else "")

    async def reconnect(self, session, csrf, password: str, chamber_id: str) -> ChamberSlot:
        """ADMIN recovery after a dropped transport: replace the controller.

        The single-use controller is never reused, and nothing here claims
        STOPPED without a fresh GOOD readback. A healthy chamber, a STOP in
        progress and an active profile run are refused.
        """
        admin = self._admin(session, csrf, password)
        async with self._mutation:
            slot = self.slot(chamber_id)
            if slot.error == DUPLICATE_ERROR:
                return slot
            if slot.online and not (slot.runtime.profile_run_active()
                                    or self.needs_recovery(slot)):
                detail = "Controller is healthy or a STOP is in progress; nothing to recover"
                self._audit(admin, "chamber.reconnect", "DENIED",
                            chamber_id=chamber_id, detail=detail)
                raise ChamberSafetyError(detail)
            return await self._rebuild(admin, "chamber.reconnect", slot)

    async def _rebuild(self, admin, action: str, slot: ChamberSlot) -> ChamberSlot:
        """Check the configuration, release any old runtime, then connect anew.

        Caller holds ``_mutation``.
        """
        chamber_id = slot.chamber_id
        old = slot.runtime
        try:
            if old is not None and old.profile_run_active():
                raise ChamberSafetyError(
                    "A profile run is active on this chamber; stop it first")
            if slot.source == "environment":
                env = self._process_env
            else:
                if slot.settings is None:
                    return slot
                slot.settings.validate()
                self._check_unique(slot.settings, ignore=chamber_id)
                env = self._entry_env(slot.settings, migrated=slot.migrated)
            # Rules only (no device I/O): a refusal leaves the old runtime as it was.
            await asyncio.to_thread(self._build, slot, env, connect=False)
        except Exception as exc:
            if old is None:
                slot.error = f"{type(exc).__name__}: {exc}"
            self._audit(admin, action, "DENIED", chamber_id=chamber_id, detail=str(exc))
            raise
        note = ""
        if old is not None:
            slot.error = "Reconnecting; chamber state unverified"
            note = await asyncio.to_thread(self._try_stop, old)
            try:
                await old.close()
            except Exception as exc:
                if not old.released:
                    # Keep it: it still owns the device, and a repeat retries
                    # both STOP and close.
                    slot.error = (f"Old controller still holds the device "
                                  f"({type(exc).__name__}: {exc}); {note}. "
                                  "Press Reconnect to try again")
                    self._audit(admin, action, "FAILED", chamber_id=chamber_id,
                                detail=slot.error)
                    raise ChamberSafetyError(slot.error) from exc
            slot.runtime = None
        await self._connect_slot(slot, env)
        self._audit(admin, action, "SUCCESS" if slot.online else "FAILED",
                    chamber_id=chamber_id,
                    detail="; ".join(part for part in (note, slot.error) if part))
        return slot

    @classmethod
    def _try_stop(cls, runtime: ChamberRuntime) -> str:
        """Best-effort STOP over the old connection before it is dropped."""
        try:
            cls._stop_and_verify(runtime)
        except Exception as exc:
            return f"STOP not verified ({type(exc).__name__})"
        return "STOP verified before reconnect"

    async def remove(self, session, csrf, password: str, chamber_id: str) -> None:
        """STOP, verify STOPPED, close and forget one chamber."""
        admin = self._admin(session, csrf, password)
        async with self._mutation:
            try:
                slot = self.slot(chamber_id)
                if not slot.removable:
                    raise ChamberSafetyError(
                        "This chamber is configured by the server environment and "
                        "cannot be removed here")
                if len(self.slots()) <= 1:
                    raise ChamberSafetyError("Add another chamber before removing the last one")
                if self._catalogue_error:
                    raise ChamberSafetyError(
                        "Chamber catalogue is unreadable; fix it before removing chambers")
                runtime = slot.runtime
                if runtime is not None:
                    if runtime.profile_run_active():
                        raise ChamberSafetyError(
                            "A profile run is active on this chamber; stop it first")
                    await asyncio.to_thread(self._stop_and_verify, runtime)
            except Exception as exc:
                self._audit(admin, "chamber.remove", "DENIED", chamber_id=chamber_id,
                            detail=str(exc))
                raise
            if runtime is not None:
                await runtime.close()
            with self._lock:
                self._slots.pop(chamber_id, None)
            self._persist()
            self._audit(admin, "chamber.remove", "SUCCESS", chamber_id=chamber_id,
                        detail=slot.adapter_key)

    @staticmethod
    def _stop_and_verify(runtime: ChamberRuntime) -> None:
        manager = runtime.manager
        manager.stop(runtime.chamber_id)
        snapshot = manager.status(runtime.chamber_id)
        if not (snapshot.operation_state is OperationState.STOPPED
                and snapshot.quality is ReadingQuality.GOOD):
            raise ChamberSafetyError(
                "STOP could not be verified (state "
                f"{snapshot.operation_state.value}, {snapshot.quality.value}); "
                "the chamber stays connected and supervised")

