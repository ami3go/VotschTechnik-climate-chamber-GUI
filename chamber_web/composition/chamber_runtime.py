"""MC-03: everything one chamber needs, composed in one place.

A :class:`ChamberRuntime` owns, for exactly one ``chamber_id``: its validated
physical authorization (or none for a simulator), operating mode, H02 permit
runtime, G04 manager/controller, dashboard poller, G05 manual control, G06
profile execution service and, where required, its independent watchdog.

Construction reuses exactly the launch-time validation functions that used to
run once in ``main.py`` (``hil_authorization_from_env``,
``check_hil_deployment``, ``lab_mode_from_env``, ``supervised_runtime_from_env``)
so a chamber added while the server runs is held to the same rules as one
configured at start. Nothing here is reachable from browser input except via
the password-confirmed chamber registry.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping

from chamber_web.adapters.registry import (
    AdapterContext, AdapterRegistry, backend_id_for, default_adapter_registry,
)
from chamber_web.domain.chamber import ChamberSafetyError, validate_chamber_id
from chamber_web.domain.config import ChamberConfig
from chamber_web.hil.lab_mode import LabMode, lab_mode_from_env, operational_watchdog_limits
from chamber_web.hil.physical import HilAuthorization, check_hil_deployment, hil_authorization_from_env
from chamber_web.hil.pin import require_hil_pin
from chamber_web.hil.supervised_profile import SupervisedProfileRuntime, supervised_runtime_from_env
from chamber_web.services.chamber_manager import ChamberManager
from chamber_web.services.dashboard import DashboardService

_LOG = logging.getLogger(__name__)
# Settings that describe ONE chamber. Everything else in the process
# environment (deployment, LAN opt-in, operator PIN for tests) is shared.
CHAMBER_SPECIFIC_KEYS = frozenset({
    "CHAMBER_HIL_ADDRESS", "CHAMBER_HIL_EXPECTED_SERIAL", "CHAMBER_HIL_TEMP_MIN_C",
    "CHAMBER_HIL_TEMP_MAX_C", "CHAMBER_HIL_ACK", "CHAMBER_HIL_CHAMBER_ID",
    "CHAMBER_LAB_MODE", "CHAMBER_LAB_GRADIENTS", "CHAMBER_LAB_MEASURED_MARGIN_C",
    "CHAMBER_OPERATIONAL_MODE", "CHAMBER_H02_PERMIT_FILE", "CHAMBER_H02_TRUSTED_KEY",
    "CHAMBER_H02_WITNESS", "CHAMBER_GUI_COMMIT", "CHAMBER_DRIVER_COMMIT",
    "CHAMBER_SIMULATOR_HOST", "CHAMBER_SIMULATOR_PORT",
    "CHAMBER_SIMULATOR_TEMP_MIN_C", "CHAMBER_SIMULATOR_TEMP_MAX_C",
})


def chamber_environment(process_env: Mapping[str, str],
                        chamber_env: Mapping[str, str]) -> dict[str, str]:
    """The process environment with chamber-specific keys replaced.

    Chamber keys from the process are dropped first so one chamber's
    environment can never leak into another chamber's authorization.
    """
    base = {key: value for key, value in process_env.items()
            if key not in CHAMBER_SPECIFIC_KEYS}
    base.update(chamber_env)
    return base


class ChamberRuntime:
    """One chamber's composed services. Build with :meth:`build`."""

    def __init__(self) -> None:  # use build(); kept trivial for typing
        raise TypeError("Use ChamberRuntime.build()")

    @classmethod
    def build(cls, *, adapter_key: str, chamber_id: str, env: Mapping[str, str],
              process_env: Mapping[str, str], security, deployment_policy,
              label: str = "", source: str = "catalogue", removable: bool = True,
              adapters: AdapterRegistry | None = None,
              lease_directory: Path | None = None,
              hil_driver_factory: Callable | None = None,
              simulated_slew_c_per_s: float = 0.25,
              watchdog_root_provider: Callable[[], Path] | None = None,
              connect: bool = True) -> "ChamberRuntime":
        self = object.__new__(cls)
        adapters = adapters or default_adapter_registry()
        spec = adapters.get(adapter_key)
        self.adapter_key = adapter_key
        self.adapter_label = spec.label
        self.source = source
        self.removable = removable
        self._security = security
        self._lock = threading.RLock()
        self._execution = None
        self._watchdog_root_provider = watchdog_root_provider
        self.supervision = None
        self._started = False
        self._closed = False

        # --- launch-time rules, applied per chamber -------------------------
        hil: HilAuthorization | None = hil_authorization_from_env(env)
        if spec.physical and hil is None:
            raise ChamberSafetyError(
                f"{spec.label} needs a complete physical chamber configuration")
        if not spec.physical and hil is not None:
            raise ChamberSafetyError("A simulator chamber cannot carry hardware settings")
        if hil is not None:
            chamber_id = hil.chamber_id
        self.chamber_id = validate_chamber_id(chamber_id)
        self.label = label.strip() or self.chamber_id
        check_hil_deployment(hil, deployment_policy, process_env)
        if hil is not None and env.get("CHAMBER_HIL_RUN_TESTS") == "1":
            require_hil_pin(env)
        lab: LabMode | None = lab_mode_from_env(env, hil_present=hil is not None)
        if lab is not None and lab.independent_watchdog and deployment_policy.is_lab:
            raise ChamberSafetyError(
                "Operational Mode requires localhost or HTTPS LAN; plain HTTP lab mode is refused")
        self.hil = hil
        self.lab = lab
        self.supervised: SupervisedProfileRuntime | None = supervised_runtime_from_env(
            env, hil_present=hil is not None, supervisor_alive=lambda: False)
        if hil is not None:
            weak_password, weak_pin = security.factory_credentials_active()
            if weak_password or weak_pin:
                _LOG.warning(
                    "Physical chamber %s: factory administrator %s remain active. "
                    "Change them under Admin to reduce unauthorized access.",
                    self.chamber_id,
                    "password and PIN" if weak_password and weak_pin
                    else "password" if weak_password else "PIN")
        self.mode = ("Simulation" if hil is None else
                     "Physical operational" if lab is not None and lab.independent_watchdog else
                     "Physical lab" if lab is not None else "Physical HIL")

        # --- device composition --------------------------------------------
        from chamber_web.security.guards import AuthorizedChamber
        from chamber_web.services.manual_control import ManualControlService

        simulator_host = (env.get("CHAMBER_SIMULATOR_HOST", "").strip()
                          if hil is None else "")
        if adapter_key == "votsch-simulator" and not simulator_host:
            raise ChamberSafetyError("Vötsch simulator host is required")
        try:
            simulator_port = int(env.get("CHAMBER_SIMULATOR_PORT", "2049"))
            simulator_min = float(env.get("CHAMBER_SIMULATOR_TEMP_MIN_C", "-40"))
            simulator_max = float(env.get("CHAMBER_SIMULATOR_TEMP_MAX_C", "130"))
        except (TypeError, ValueError) as exc:
            raise ChamberSafetyError("Invalid Vötsch simulator connection settings") from exc
        config = ChamberConfig(
            self.chamber_id, backend_id_for(adapter_key),
            hil.address if hil is not None else simulator_host or None,
            port=simulator_port, temperature_min_c=simulator_min,
            temperature_max_c=simulator_max,
        )
        context = AdapterContext(
            config, authorization=hil,
            gradient_writes=lab is not None and lab.gradients,
            simulated_slew_c_per_s=simulated_slew_c_per_s if hil is None else 0.0,
            hil_driver_factory=hil_driver_factory)

        def factory(cfg, allow_test_backend=False):
            if cfg != config:
                raise ChamberSafetyError("Unexpected chamber configuration")
            return adapters.create(adapter_key, context)

        self.config = config
        self.manager = ChamberManager([config], backend_factory=factory,
                                      lease_directory=lease_directory)
        if connect:
            try:
                self.manager.connect(self.chamber_id)
            except BaseException:
                # Release the lease/worker so a later retry can reconnect.
                try:
                    self.manager.disconnect(self.chamber_id)
                except Exception:
                    pass
                raise
        self.dashboard = DashboardService(self.manager, self.chamber_id,
                                          disconnect_on_close=True)
        self.manual = ManualControlService(
            self.manager, self.dashboard, AuthorizedChamber(self.manager, security),
            security, self.chamber_id, physical_hil=hil,
            physical_backend_id=config.backend_id)
        return self

    # --- identity / presentation -------------------------------------------
    @property
    def is_physical(self) -> bool:
        return self.hil is not None

    @property
    def manual_guard(self):
        return self.manual._authorized

    def supervisor_alive(self) -> bool:
        host = self.supervision
        return host is not None and host.alive()

    @property
    def released(self) -> bool:
        """True once the controller no longer holds the device."""
        return self.manager.released(self.chamber_id)

    # --- profiles ------------------------------------------------------------
    @property
    def execution_service(self):
        with self._lock:
            return self._execution

    def attach_execution(self, service) -> None:
        """Bind this chamber's G06 runner host so removal/shutdown STOPs it."""
        with self._lock:
            if self._closed:
                raise ChamberSafetyError(f"Chamber {self.chamber_id} has been removed")
            if self._execution is not None and self._execution is not service:
                raise ChamberSafetyError("Chamber already has a profile execution service")
            self._execution = service
            service._attached_runtime = self

    def profile_run_active(self) -> bool:
        """True while this chamber's profile runner has not reached a terminal state."""
        from chamber_web.execution.profile_runner import TERMINAL
        with self._lock:
            execution = self._execution
        runner = execution.runner if execution is not None else None
        return runner is not None and runner.state is not None and runner.state not in TERMINAL

    # --- lifecycle -------------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._start_supervision()
        await self.dashboard.start()

    def _start_supervision(self) -> None:
        if self.hil is None or (self.supervised is None and not (
                self.lab is not None and self.lab.independent_watchdog)):
            return
        from chamber_web.hil.supervision import SupervisionHost
        limits = (self.supervised.permit.watchdog if self.supervised is not None
                  else operational_watchdog_limits())
        root = (self._watchdog_root_provider() if self._watchdog_root_provider
                else Path.home() / ".chamber_web" / "watchdog")
        host = SupervisionHost(limits, evidence_dir=root / self.chamber_id,
                               chamber_id=self.hil.chamber_id,
                               serial_number=self.hil.expected_serial)
        host.start()
        self.supervision = host
        if self.supervised is not None:
            self.supervised = replace(self.supervised, supervision=host,
                                      supervisor_alive=self.supervisor_alive)

    async def close(self) -> None:
        """STOP any profile run, then watchdog, then the device connection.

        A close that fails can be repeated.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            execution, self._execution = self._execution, None
        try:
            try:
                if execution is not None:
                    await execution.shutdown()
            finally:
                try:
                    if self.supervision is not None:
                        host, self.supervision = self.supervision, None
                        host.close()
                finally:
                    await self.dashboard.close()
        except BaseException:
            with self._lock:
                self._closed = False
            raise
