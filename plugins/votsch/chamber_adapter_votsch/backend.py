"""ONLY module permitted to import the externally maintained Vötsch driver.

Physical I/O is disabled unless an explicit launch-time ``HilAuthorization``
is supplied (see ``chamber_web.hil.physical``). Mock-factory instances exercise
protocol mapping without opening chamber connections.
"""
from __future__ import annotations

import math
import sys
import threading
from datetime import datetime, timezone
from typing import Callable

from chamber_web.domain.chamber import (
    ChamberCapabilities, ChamberIdentity, ChamberIdentityMismatch, ChamberSnapshot,
    ChamberSafetyError, OperationState, ReadingQuality, UnsupportedCapability,
    finite_temperature,
)

# Gradient ranges accepted by the pinned driver's 11068/11072 setters (K/min).
GRADIENT_UP_RANGE_C_PER_MIN = (0.01, 5.0)
GRADIENT_DOWN_RANGE_C_PER_MIN = (0.01, 3.5)


def _optional_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class VotschBackend:
    def __init__(self, chamber_id: str, ip: str, *, mock_driver_factory: Callable | None = None,
                 hil=None, hil_driver_factory: Callable | None = None,
                 gradient_writes: bool = False):
        if mock_driver_factory is not None and hil is not None:
            raise ChamberSafetyError("A backend is either simulated or physical HIL, never both")
        if hil is not None and (hil.chamber_id != chamber_id or hil.address != ip):
            raise ChamberSafetyError("HIL authorization does not match this chamber/endpoint")
        if hil is None and hil_driver_factory is not None:
            raise ChamberSafetyError("HIL driver factory requires a HIL authorization")
        if gradient_writes and hil is None and mock_driver_factory is None:
            raise ChamberSafetyError("Gradient writes require HIL or an explicit simulator driver")
        self._chamber_id = chamber_id
        self._ip = ip
        self._factory = mock_driver_factory
        self._hil = hil
        self._hil_factory = hil_driver_factory
        self._driver = None
        self._identity: ChamberIdentity | None = None
        self._ramp: tuple[float, float] | None = None
        # Isolated-lab mode only: profile gradients write 11068/11072.
        self._gradient_writes = bool(gradient_writes)
        self._digital_outputs: tuple[tuple[int, str], ...] = ()

    @property
    def simulation_only(self) -> bool:
        # Only an explicitly injected mock factory is a simulation.
        return self._factory is not None

    @property
    def physical_authorized(self) -> bool:
        # Only an explicit launch-time HIL authorization enables physical I/O.
        return self._hil is not None

    def connect(self) -> None:
        if self._factory is not None:
            self._driver = self._factory()
            return
        if self._hil is None:
            # Hardware requires an explicit supervised HIL authorization.
            raise ChamberSafetyError("Physical Vötsch I/O DISABLED without HIL authorization")
        factory = self._hil_factory or self._default_hil_driver
        driver = factory()
        try:
            serial = str(driver.serial_number).strip()
            if serial != self._hil.expected_serial:
                raise ChamberIdentityMismatch(
                    "Connected chamber serial does not match CHAMBER_HIL_EXPECTED_SERIAL")
            self._identity = ChamberIdentity(
                self._chamber_id, "votsch", "Vötsch", str(driver.test_system_type).strip(),
                serial, is_simulation=False)
            # Read-only: the 11002 setpoint readback follows these device ramps.
            ramp = (float(driver.gradient_up), float(driver.gradient_down))
            if not all(math.isfinite(rate) and 0 < rate <= 60 for rate in ramp):
                raise ChamberSafetyError("Chamber setpoint gradients unavailable or invalid")
            self._ramp = ramp
            try:
                self._digital_outputs = self._enumerate_digital_outputs(driver)
            except ChamberSafetyError:
                raise
            except Exception as exc:
                raise ChamberSafetyError(
                    "Chamber digital outputs unavailable or invalid") from exc
        except BaseException:
            driver.disconnect()
            raise
        self._driver = driver

    @staticmethod
    def _enumerate_digital_outputs(driver) -> tuple[tuple[int, str], ...]:
        """Advertise only outputs the device reports; never assume a count."""
        count = driver.number_of_digital_outputs
        if type(count) is not int or not 1 <= count <= 64:
            raise ChamberSafetyError("Chamber digital output count unavailable or invalid")
        outputs = []
        for number in range(1, count + 1):
            name = driver.digital_output_name(number)
            if not isinstance(name, str) or not name.strip():
                raise ChamberSafetyError("Chamber digital output name unavailable or invalid")
            outputs.append((number, name.strip()))
        return tuple(outputs)

    def _default_hil_driver(self):
        from VotschTechnikClimateChamber import ClimateChamber
        # Driver-level limits are a second, independent guard on the envelope.
        return ClimateChamber(self._ip, self._hil.temperature_min_c,
                              self._hil.temperature_max_c, timeout=2)

    def disconnect(self) -> None:
        if self._driver is not None:
            try:
                self._driver.disconnect()
            finally:
                self._driver = None
                self._identity = None
                self._digital_outputs = ()

    def _require(self):
        if self._driver is None:
            raise ChamberSafetyError("Vötsch backend not connected / not approved")
        return self._driver

    def identify(self) -> ChamberIdentity:
        driver = self._require()
        if self._hil is not None:
            return self._identity
        return ChamberIdentity(self._chamber_id, "votsch", "Vötsch",
                               str(driver.test_system_type), str(driver.serial_number),
                               is_simulation=self._factory is not None)

    def capabilities(self) -> ChamberCapabilities:
        # Mock limits are for contract tests ONLY, not a physical certification.
        if self._hil is not None:
            # Software envelope from the HIL authorization; NOT a chamber certification.
            writes = self._gradient_writes
            return ChamberCapabilities(self._hil.temperature_min_c,
                                       self._hil.temperature_max_c, True, True, True,
                                       supports_ramp_up=writes, supports_ramp_down=writes,
                                       ramp_up_range_c_per_min=(
                                           GRADIENT_UP_RANGE_C_PER_MIN if writes else None),
                                       ramp_down_range_c_per_min=(
                                           GRADIENT_DOWN_RANGE_C_PER_MIN if writes else None),
                                       setpoint_readback_ramp_c_per_min=self._ramp,
                                       digital_outputs=self._digital_outputs)
        if self._factory is None:
            return ChamberCapabilities(0, 1, False, False, False)
        return ChamberCapabilities(-20, 80, True, True, True)

    def read_status(self) -> ChamberSnapshot:
        driver = self._require()
        if self._hil is not None and str(driver.serial_number).strip() != self._identity.serial_number:
            # Re-verified on every read: an endpoint swap must never be controlled.
            raise ChamberIdentityMismatch("Chamber serial changed during the HIL session")
        return ChamberSnapshot(
            self.identify(), float(driver.temperature_measured),
            float(driver.temperature_set_point),
            OperationState.RUNNING if driver.is_running else OperationState.STOPPED,
            ReadingQuality.GOOD, datetime.now(timezone.utc),
            gradient_up_c_per_min=_optional_float(
                getattr(driver, "gradient_up", None)),
            gradient_down_c_per_min=_optional_float(
                getattr(driver, "gradient_down", None)),
        )

    def set_temperature(self, target_c: float) -> None:
        caps = self.capabilities()
        self._require().temperature_set_point = finite_temperature(
            target_c, caps.temperature_min_c, caps.temperature_max_c
        )

    def start(self) -> None:
        self._require().start()

    def stop(self) -> None:
        self._require().stop()

    def read_digital_output(self, number: int) -> bool:
        if type(number) is not int or not 1 <= number <= 64:
            raise UnsupportedCapability("Digital output number must be 1..64")
        driver = self._require()
        self._require_verified_output(number)
        value = driver.read_digital_output(number)
        if type(value) is not bool:
            raise ChamberSafetyError("Digital output readback was not boolean")
        return value

    def set_digital_output(self, number: int, state: bool) -> None:
        if type(number) is not int or not 1 <= number <= 64 or type(state) is not bool:
            raise UnsupportedCapability("Digital output number/state invalid")
        driver = self._require()
        self._require_verified_output(number)
        driver.set_digital_output(number, state)

    def _require_verified_output(self, number: int) -> None:
        if self._hil is None:
            return
        if number not in {item[0] for item in self._digital_outputs}:
            raise UnsupportedCapability(
                "Digital output is not verified on this physical chamber")

    def _set_gradient(self, direction: str, rate_c_per_min: float) -> None:
        if not self._gradient_writes:
            raise UnsupportedCapability("Ramp units and support are not HIL certified")
        low, high = (GRADIENT_UP_RANGE_C_PER_MIN if direction == "up"
                     else GRADIENT_DOWN_RANGE_C_PER_MIN)
        if (isinstance(rate_c_per_min, bool) or
                not isinstance(rate_c_per_min, (int, float)) or
                not math.isfinite(rate_c_per_min) or not low <= rate_c_per_min <= high):
            raise UnsupportedCapability(f"Gradient {direction} must be {low}..{high} °C/min")
        driver = self._require()
        setattr(driver, "gradient_" + direction, float(rate_c_per_min))
        # The 11002 readback now ramps at the new rate; keep it current so
        # setpoint waits are sized from what the chamber will actually do.
        if self._ramp is not None:
            up, down = self._ramp
            self._ramp = ((float(rate_c_per_min), down) if direction == "up"
                          else (up, float(rate_c_per_min)))

    def set_ramp_up(self, rate_c_per_min: float) -> None:
        self._set_gradient("up", rate_c_per_min)

    def set_ramp_down(self, rate_c_per_min: float) -> None:
        self._set_gradient("down", rate_c_per_min)



class VotschSimulatorBackend(VotschBackend):
    """Explicit S!MPAC simulator adapter using only the public Python driver.

    The simulator endpoint is never treated as physical HIL. Connection is
    accepted only when the driver's read-only identity reports both a
    SIMULATED model marker and a SIM-* serial. There is no physical fallback.
    """

    def __init__(self, chamber_id: str, host: str, *, port: int = 2049,
                 temperature_min_c: float = -40.0,
                 temperature_max_c: float = 130.0,
                 driver_factory: Callable | None = None):
        if (not isinstance(host, str) or not host or host != host.strip()
                or len(host) > 255
                or any(ch.isspace() or ch in "/@?#" or ord(ch) == 92 for ch in host)):
            raise ChamberSafetyError("Vötsch simulator host must be a hostname or IP address")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ChamberSafetyError("Vötsch simulator port must be in 1..65535")
        if (isinstance(temperature_min_c, bool) or isinstance(temperature_max_c, bool)
                or not isinstance(temperature_min_c, (int, float))
                or not isinstance(temperature_max_c, (int, float))
                or not math.isfinite(float(temperature_min_c))
                or not math.isfinite(float(temperature_max_c))
                or not -40 <= temperature_min_c < temperature_max_c <= 130):
            raise ChamberSafetyError("Vötsch simulator temperature envelope is invalid")

        self._simulator_limits = (float(temperature_min_c), float(temperature_max_c))

        def make_driver():
            if driver_factory is not None:
                return driver_factory()
            from VotschTechnikClimateChamber import ClimateChamber
            return ClimateChamber(
                host, self._simulator_limits[0], self._simulator_limits[1],
                timeout=2, port=port,
            )

        super().__init__(chamber_id, host, mock_driver_factory=make_driver,
                         gradient_writes=True)

    def connect(self) -> None:
        super().connect()
        driver = self._require()
        try:
            model = str(driver.test_system_type).strip()
            serial = str(driver.serial_number).strip()
            if "SIMULATED" not in model.upper() or not serial.upper().startswith("SIM-"):
                raise ChamberIdentityMismatch(
                    "Endpoint did not identify as the explicit Vötsch software simulator; "
                    "physical chamber connections are refused")
            ramp = (float(driver.gradient_up), float(driver.gradient_down))
            if not all(math.isfinite(rate) and 0 < rate <= 60 for rate in ramp):
                raise ChamberSafetyError("Simulator gradient readback is unavailable or invalid")
            outputs = self._enumerate_digital_outputs(driver)
            self._identity = ChamberIdentity(
                self._chamber_id, "votsch-simulator", "Vötsch Technik (simulated)",
                model, serial, is_simulation=True,
            )
            self._ramp = ramp
            self._digital_outputs = outputs
        except BaseException:
            try:
                driver.disconnect()
            except Exception:
                pass
            self._driver = None
            self._identity = None
            self._ramp = None
            self._digital_outputs = ()
            raise

    def identify(self) -> ChamberIdentity:
        driver = self._require()
        if self._identity is None:
            raise ChamberSafetyError("Vötsch simulator identity has not been verified")
        model = str(driver.test_system_type).strip()
        serial = str(driver.serial_number).strip()
        if model != self._identity.model or serial != self._identity.serial_number:
            raise ChamberIdentityMismatch("Simulator identity changed during the session")
        return self._identity

    def capabilities(self) -> ChamberCapabilities:
        return ChamberCapabilities(
            self._simulator_limits[0], self._simulator_limits[1],
            True, True, True,
            supports_ramp_up=True, supports_ramp_down=True,
            ramp_up_range_c_per_min=GRADIENT_UP_RANGE_C_PER_MIN,
            ramp_down_range_c_per_min=GRADIENT_DOWN_RANGE_C_PER_MIN,
            setpoint_readback_ramp_c_per_min=self._ramp,
            digital_outputs=self._digital_outputs,
        )

    def _require_verified_output(self, number: int) -> None:
        if number not in {item[0] for item in self._digital_outputs}:
            raise UnsupportedCapability(
                "Digital output is not reported by the connected simulator")

    def disconnect(self) -> None:
        try:
            super().disconnect()
        finally:
            self._ramp = None


def verify_bundled_driver_import() -> str:
    """Packaging-only check: import the external driver without connecting hardware."""
    from VotschTechnikClimateChamber import ClimateChamber
    from VotschTechnikClimateChamber import __version__ as driver_version

    if not callable(ClimateChamber):
        raise RuntimeError("Frozen Vötsch driver entry point is not callable")
    # Earlier W01 self-tests checked only the package root. That missed a
    # missing discovery submodule in some installations/frozen builds.
    from VotschTechnikClimateChamber.discovery import discover_chambers
    if not callable(discover_chambers):
        raise RuntimeError("Frozen Vötsch discovery entry point is not callable")
    return str(driver_version)


# Discovery remains in the external driver. This adapter is the sole permitted
# GUI-to-driver import boundary, including for read-only identification probes.
_DISCOVERY_LOCK = threading.Lock()


def discover_votsch_chambers(network: str | None = None):
    """Manual, administrator-authorized discovery; never connects a controller.

    An in-process lock prevents simultaneous scans by multiple browser clients.
    The driver enforces CIDR boundaries, per-socket timeouts and a total watchdog.
    """
    if not _DISCOVERY_LOCK.acquire(blocking=False):
        raise RuntimeError("Another chamber discovery scan is already running")
    try:
        try:
            from VotschTechnikClimateChamber.discovery import discover_chambers
        except ImportError as exc:
            if getattr(sys, "frozen", False):
                resolution = ("The server is a frozen executable: updating a Python "
                              "virtual environment cannot modify it. Rebuild/reinstall "
                              "the Windows offline bundle including the pinned driver.")
            else:
                resolution = (
                    f"Server Python: {sys.executable}. Run "
                    "'python setup_environment.py --check-driver' in the GUI "
                    "checkout, then launch the server with that checkout's "
                    ".venv Python. Restart any older server process.")
            raise RuntimeError(
                f"Vötsch driver discovery is unavailable: {exc}. {resolution}"
            ) from exc
        return discover_chambers(network=network)
    finally:
        _DISCOVERY_LOCK.release()
