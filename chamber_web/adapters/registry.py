"""Explicit backend registry/factory; never import arbitrary modules from UI input."""
from __future__ import annotations

import math
import os
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.domain.config import ChamberConfig


def simulated_ramp_range() -> tuple[float, float] | None:
    """Opt-in simulated gradient range, e.g. ``CHAMBER_SIM_RAMP_C_PER_MIN=0.1,10``."""
    raw = os.environ.get("CHAMBER_SIM_RAMP_C_PER_MIN", "").strip()
    if not raw or raw.lower() in {"off", "none", "0"}:
        return None
    parts = [part.strip() for part in raw.split(",")]
    try:
        low, high = (float(part) for part in parts)
    except (TypeError, ValueError) as exc:
        raise ChamberSafetyError("Invalid simulated gradient range") from exc
    if (len(parts) != 2 or not math.isfinite(low) or not math.isfinite(high)
            or not 0 < low <= high <= 60):
        raise ChamberSafetyError("Invalid simulated gradient range")
    return low, high


def make_backend(config: ChamberConfig, *, allow_test_backend: bool = False):
    # Only this adapter registry checks model-specific connection requirements.
    if config.backend_id == "votsch" and not config.address:
        raise ChamberSafetyError("Vötsch endpoint required")
    if config.backend_id != "votsch" and config.address:
        raise ChamberSafetyError("Unexpected endpoint for simulation backend")
    # Localized imports keep services/domain independent of manufacturer modules.
    if config.backend_id == "fake":
        from .fake import FakeBackend
        return FakeBackend(config.chamber_id,
                           ramp_range_c_per_min=simulated_ramp_range())
    if config.backend_id == "votsch":
        from .votsch import VotschBackend
        return VotschBackend(config.chamber_id, config.address or "")
    if config.backend_id == "alternate_stub" and allow_test_backend:
        from .alternate_stub import AlternateStubBackend
        return AlternateStubBackend(config.chamber_id)
    raise ChamberSafetyError("Test-only backend cannot be configured for production")


# --------------------------------------------------------------------------
# MC-01 driver adapter registry
# --------------------------------------------------------------------------
#
# A chamber names its driver by a registry *key*. The browser can only choose
# among registered keys; it can never name a module. Built-in adapters are
# always present. Third-party adapters are installed Python packages that
# expose an ``chamber_web.adapters`` entry point and are loaded only when the
# server operator allow-lists the entry-point name in CHAMBER_ADAPTER_PLUGINS.
# A plugin that fails to load is recorded as unavailable; it never prevents
# the server or other chambers from starting.


PLUGIN_GROUP = "chamber_web.adapters"
PLUGIN_ALLOWLIST_ENV = "CHAMBER_ADAPTER_PLUGINS"
_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Every backend must implement the full vendor-neutral port.
BACKEND_METHODS = (
    "connect", "disconnect", "identify", "capabilities", "read_status",
    "set_temperature", "start", "stop", "set_ramp_up", "set_ramp_down",
    "read_digital_output", "set_digital_output",
)


@dataclass(frozen=True)
class AdapterContext:
    """Trusted server-side inputs for creating one chamber backend."""
    config: ChamberConfig
    # Validated HilAuthorization for physical adapters; None for simulators.
    authorization: Any = None
    gradient_writes: bool = False
    simulated_slew_c_per_s: float = 0.0
    # Test seam for the physical Vötsch adapter (mocked driver).
    hil_driver_factory: Callable | None = None


@dataclass(frozen=True)
class AdapterSpec:
    key: str
    label: str
    # True: talks to real hardware and needs a HilAuthorization.
    physical: bool
    factory: Callable[[AdapterContext], Any]
    source: str = "built-in"
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not _KEY.fullmatch(self.key):
            raise ChamberSafetyError("Adapter key must be 1-32 lowercase letters, digits, _ or -")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ChamberSafetyError("Adapter label is required")
        if type(self.physical) is not bool or not callable(self.factory):
            raise ChamberSafetyError("Adapter spec is malformed")


@dataclass(frozen=True)
class UnavailableAdapter:
    name: str
    source: str
    error: str


def _simulator_factory(context: AdapterContext):
    from .fake import FakeBackend
    return FakeBackend(context.config.chamber_id,
                       slew_c_per_s=context.simulated_slew_c_per_s,
                       ramp_range_c_per_min=simulated_ramp_range())


def _votsch_factory(context: AdapterContext):
    from .votsch import VotschBackend
    return VotschBackend(context.config.chamber_id, context.config.address or "",
                         hil=context.authorization,
                         hil_driver_factory=context.hil_driver_factory,
                         gradient_writes=context.gradient_writes)


BUILT_IN_ADAPTERS = (
    AdapterSpec("simulator", "Simulator (no hardware)", False, _simulator_factory,
                description="In-memory simulated chamber"),
    AdapterSpec("votsch", "Vötsch climate chamber (TCP/IP)", True, _votsch_factory,
                description="External VotschTechnik-climate-chamber-Python driver"),
)
# Chamber settings use the adapter key; controller configs keep their
# historical backend ids.
BACKEND_ID_FOR_ADAPTER = {"simulator": "fake"}


def backend_id_for(adapter_key: str) -> str:
    return BACKEND_ID_FOR_ADAPTER.get(adapter_key, adapter_key)


class AdapterRegistry:
    def __init__(self, specs: tuple[AdapterSpec, ...] = BUILT_IN_ADAPTERS):
        self._lock = threading.Lock()
        self._specs: dict[str, AdapterSpec] = {}
        self._unavailable: list[UnavailableAdapter] = []
        for spec in specs:
            self.register(spec)

    def register(self, spec: AdapterSpec) -> None:
        if not isinstance(spec, AdapterSpec):
            raise ChamberSafetyError("Not an AdapterSpec")
        with self._lock:
            if spec.key in self._specs:
                raise ChamberSafetyError(f"Adapter key {spec.key!r} is already registered")
            self._specs[spec.key] = spec

    def get(self, key: str) -> AdapterSpec:
        with self._lock:
            spec = self._specs.get(key)
        if spec is None:
            raise ChamberSafetyError(f"Unknown or unavailable chamber driver {key!r}")
        return spec

    def available(self) -> tuple[AdapterSpec, ...]:
        with self._lock:
            return tuple(self._specs.values())

    def unavailable(self) -> tuple[UnavailableAdapter, ...]:
        with self._lock:
            return tuple(self._unavailable)

    def is_physical(self, key: str) -> bool:
        return self.get(key).physical

    def load_plugins(self, allowlist: str | None = None, *, entry_points=None) -> None:
        """Load allow-listed third-party adapters; failures are isolated."""
        raw = os.environ.get(PLUGIN_ALLOWLIST_ENV, "") if allowlist is None else allowlist
        allowed = {name.strip() for name in raw.split(",") if name.strip()}
        if not allowed:
            return
        if entry_points is None:
            from importlib.metadata import entry_points as _entry_points
            entry_points = _entry_points(group=PLUGIN_GROUP)
        found = set()
        for point in entry_points:
            if point.name not in allowed:
                continue
            found.add(point.name)
            source = f"plugin:{point.name}"
            try:
                loaded = point.load()
                specs = loaded() if callable(loaded) and not isinstance(loaded, AdapterSpec) else loaded
                if isinstance(specs, AdapterSpec):
                    specs = (specs,)
                specs = tuple(specs)
                if not specs or not all(isinstance(s, AdapterSpec) for s in specs):
                    raise ChamberSafetyError("entry point must return AdapterSpec(s)")
                for spec in specs:
                    self.register(AdapterSpec(spec.key, spec.label, spec.physical,
                                              spec.factory, source, spec.description))
            except Exception as exc:  # isolate any plugin failure
                with self._lock:
                    self._unavailable.append(UnavailableAdapter(
                        point.name, source, f"{type(exc).__name__}: {exc}"))
        for name in sorted(allowed - found):
            with self._lock:
                self._unavailable.append(UnavailableAdapter(
                    name, f"plugin:{name}", "allow-listed but not installed"))

    def create(self, key: str, context: AdapterContext):
        """Create and contract-check one backend; refuse anything unsafe."""
        spec = self.get(key)
        if spec.physical and context.authorization is None:
            raise ChamberSafetyError(
                f"Driver {spec.label!r} talks to hardware and needs a validated "
                "physical chamber authorization")
        if not spec.physical and context.authorization is not None:
            raise ChamberSafetyError("A simulator driver cannot take a hardware authorization")
        try:
            backend = spec.factory(context)
        except ChamberSafetyError:
            raise
        except Exception as exc:
            raise ChamberSafetyError(
                f"Driver {spec.key!r} failed to create a backend: "
                f"{type(exc).__name__}: {exc}") from exc
        missing = [name for name in BACKEND_METHODS
                   if not callable(getattr(backend, name, None))]
        if missing:
            raise ChamberSafetyError(
                f"Driver {spec.key!r} does not implement the chamber interface "
                f"(missing: {', '.join(missing)})")
        simulated = getattr(backend, "simulation_only", False) is True
        authorized = getattr(backend, "physical_authorized", False) is True
        if not spec.physical and not simulated:
            raise ChamberSafetyError(
                f"Driver {spec.key!r} is registered as a simulator but does not "
                "declare simulation_only")
        if spec.physical and (simulated or not authorized):
            raise ChamberSafetyError(
                f"Driver {spec.key!r} must declare physical_authorized and must "
                "not declare simulation_only")
        if spec.physical:
            # Enforce the serial pin for EVERY hardware driver, independent of
            # whether the driver implements its own check.
            return SerialPinnedBackend(backend, context.authorization.expected_serial,
                                       context.config.chamber_id)
        return backend


class SerialPinnedBackend:
    """Transparent proxy that refuses a hardware identity with the wrong serial."""

    def __init__(self, backend, expected_serial: str, chamber_id: str):
        self._backend = backend
        self._expected_serial = expected_serial
        self._chamber_id = chamber_id

    def __getattr__(self, name):
        return getattr(self._backend, name)

    def identify(self):
        from chamber_web.domain.chamber import ChamberIdentityMismatch
        identity = self._backend.identify()
        if (identity.chamber_id != self._chamber_id or identity.is_simulation
                or identity.serial_number != self._expected_serial):
            raise ChamberIdentityMismatch(
                f"Connected chamber serial {identity.serial_number!r} does not match "
                f"the configured serial {self._expected_serial!r}")
        return identity


_default_registry: AdapterRegistry | None = None
_default_lock = threading.Lock()


def default_adapter_registry() -> AdapterRegistry:
    """Process-wide registry: built-ins plus allow-listed plugins (loaded once)."""
    global _default_registry
    with _default_lock:
        if _default_registry is None:
            registry = AdapterRegistry()
            registry.load_plugins()
            _default_registry = registry
        return _default_registry
