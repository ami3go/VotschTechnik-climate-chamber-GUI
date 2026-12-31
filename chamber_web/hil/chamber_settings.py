"""Administrator-saved chamber configuration, applied at the NEXT server start.

The Chambers page stores the chamber type, connection and supervised HIL
envelope in a private server-side file instead of requiring ``CHAMBER_HIL_*``
environment variables. The saved values are translated into the same
``CHAMBER_HIL_*`` mapping and validated by ``hil_authorization_from_env``, so
every launch-time rule (private IPv4, serial pin, bounded envelope, explicit
person-present acknowledgement and loopback/LAN policy) still applies.
Factory-credential warnings are advisory. A running server never switches
between simulation and hardware.

Precedence: any ``CHAMBER_HIL_*`` variable in the process environment wins over
the saved file, so scripts and hardware tests keep their explicit behaviour.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from chamber_web.domain.chamber import ChamberSafetyError, validate_chamber_id
from chamber_web.hil.commits import detect_driver_commit, detect_gui_commit
from chamber_web.hil.lab_mode import (LAB_ACKNOWLEDGEMENT, OPERATIONAL_ACKNOWLEDGEMENT)
from chamber_web.hil.physical import (
    ACKNOWLEDGEMENT, HARD_MAX_C, HARD_MIN_C, HilAuthorization, hil_authorization_from_env,
)
from chamber_web.security.paths import security_directory

CHAMBER_TYPES = {
    "simulator": "Simulator (no hardware)",
    "votsch": "Vötsch climate chamber (TCP/IP)",
    "votsch-simulator": "Vötsch Docker simulator (S!MPAC via Python driver)",
}
MAX_SETTINGS_BYTES = 16 * 1024
_HIL_ENV_KEYS = (
    "CHAMBER_HIL_ADDRESS", "CHAMBER_HIL_EXPECTED_SERIAL", "CHAMBER_HIL_TEMP_MIN_C",
    "CHAMBER_HIL_TEMP_MAX_C", "CHAMBER_HIL_ACK", "CHAMBER_HIL_CHAMBER_ID",
)


def adapter_is_physical(chamber_type: str) -> bool:
    """Whether a chamber type (driver adapter key) talks to real hardware.

    Built-in types answer without loading plugins; any other key must be a
    registered adapter (MC-01), otherwise the type is refused.
    """
    if chamber_type == "simulator":
        return False
    if chamber_type == "votsch":
        return True
    from chamber_web.adapters.registry import default_adapter_registry
    try:
        return default_adapter_registry().is_physical(chamber_type)
    except ChamberSafetyError as exc:
        raise ChamberSafetyError("Unsupported chamber type") from exc


@dataclass(frozen=True)
class ChamberSettings:
    chamber_type: str = "simulator"
    chamber_id: str = "hil-votsch"
    address: str = ""
    expected_serial: str = ""
    temperature_min_c: float = 15.0
    temperature_max_c: float = 35.0
    person_present_acknowledged: bool = False
    # Isolated-lab unattended profile execution. When enabled, the saved
    # settings launch CHAMBER_LAB_MODE at the next server start instead of the
    # signed H02 permit workflow. Physical limits, roles, G04 STOP fencing and
    # the run journal still apply.
    lab_mode: bool = False
    # Normal operational mode requires a separate independent-process watchdog.
    operational_mode: bool = False
    # Legacy H02 supervised-profile configuration. The permit itself is signed
    # by the site and only referenced here; empty keeps profile runs disabled.
    h02_permit_file: str = ""
    h02_trusted_key: str = ""
    h02_witness: str = ""
    gui_commit: str = ""
    driver_commit: str = ""
    saved_by: str = ""
    saved_at_utc: str = ""
    # Display name on the Chambers page (MC-07); defaults to chamber_id.
    label: str = ""
    # Used only by the explicit Docker simulator adapter; default S!MPAC port.
    simulator_port: int = 2049

    @property
    def is_simulated(self) -> bool:
        return not adapter_is_physical(self.chamber_type)

    def h02_environment(self) -> dict[str, str]:
        """``CHAMBER_H02_*`` mapping; empty when no permit is configured."""
        if self.is_simulated or self.lab_mode or self.operational_mode or not (
                self.h02_permit_file or self.h02_trusted_key):
            return {}
        return {
            "CHAMBER_H02_PERMIT_FILE": self.h02_permit_file,
            "CHAMBER_H02_TRUSTED_KEY": self.h02_trusted_key,
            "CHAMBER_H02_WITNESS": self.h02_witness,
            "CHAMBER_GUI_COMMIT": self.gui_commit or detect_gui_commit(),
            "CHAMBER_DRIVER_COMMIT": self.driver_commit or detect_driver_commit(),
        }

    def hil_environment(self) -> dict[str, str]:
        """Equivalent ``CHAMBER_HIL_*`` mapping; empty for the simulator."""
        if self.is_simulated:
            return {}
        return {
            "CHAMBER_HIL_CHAMBER_ID": self.chamber_id,
            "CHAMBER_HIL_ADDRESS": self.address,
            "CHAMBER_HIL_EXPECTED_SERIAL": self.expected_serial,
            "CHAMBER_HIL_TEMP_MIN_C": repr(float(self.temperature_min_c)),
            "CHAMBER_HIL_TEMP_MAX_C": repr(float(self.temperature_max_c)),
            # Lab mode is unattended, so the person-present acknowledgement is
            # not required; the HIL authorization token itself still is.
            "CHAMBER_HIL_ACK": (ACKNOWLEDGEMENT if
                                self.person_present_acknowledged or self.lab_mode or self.operational_mode
                                else ""),
        }

    def lab_environment(self) -> dict[str, str]:
        """``CHAMBER_LAB_MODE`` mapping for unattended physical profiles."""
        if self.is_simulated:
            return {}
        if self.operational_mode:
            return {"CHAMBER_OPERATIONAL_MODE": OPERATIONAL_ACKNOWLEDGEMENT}
        if self.lab_mode:
            return {"CHAMBER_LAB_MODE": LAB_ACKNOWLEDGEMENT}
        return {}

    def adapter_environment(self) -> dict[str, str]:
        """Per-chamber non-HIL endpoint settings for the explicit driver simulator."""
        if self.chamber_type != "votsch-simulator":
            return {}
        return {
            "CHAMBER_SIMULATOR_HOST": self.address,
            "CHAMBER_SIMULATOR_PORT": str(self.simulator_port),
            "CHAMBER_SIMULATOR_TEMP_MIN_C": repr(float(self.temperature_min_c)),
            "CHAMBER_SIMULATOR_TEMP_MAX_C": repr(float(self.temperature_max_c)),
        }

    def validate(self) -> HilAuthorization | None:
        """Apply exactly the launch-time HIL rules; None for the simulator."""
        if not isinstance(self.chamber_type, str):
            raise ChamberSafetyError("Unsupported chamber type")
        simulated = self.is_simulated  # refuses an unregistered type
        if self.lab_mode and self.operational_mode:
            raise ChamberSafetyError("Choose either isolated lab or operational mode")
        if len(self.label) > 64:
            raise ChamberSafetyError("Chamber name must be at most 64 characters")
        if simulated:
            validate_chamber_id(self.chamber_id)
            if self.lab_mode or self.operational_mode:
                raise ChamberSafetyError(
                    "Physical operating modes require a real chamber, not the simulator")
            if self.chamber_type == "votsch-simulator":
                host = self.address
                if (not isinstance(host, str) or not host or host != host.strip()
                        or len(host) > 255
                        or any(ch.isspace() or ch in "/@?#" or ord(ch) == 92 for ch in host)):
                    raise ChamberSafetyError("Vötsch simulator host must be a hostname or IP address")
                if type(self.simulator_port) is not int or not 1 <= self.simulator_port <= 65535:
                    raise ChamberSafetyError("Vötsch simulator port must be in 1..65535")
                low, high = self.temperature_min_c, self.temperature_max_c
                if (isinstance(low, bool) or isinstance(high, bool)
                        or not isinstance(low, (int, float))
                        or not isinstance(high, (int, float))
                        or not math.isfinite(float(low)) or not math.isfinite(float(high))
                        or not HARD_MIN_C <= low < high <= HARD_MAX_C):
                    raise ChamberSafetyError("Vötsch simulator temperature envelope is invalid")
            return None
        validate_chamber_id(self.chamber_id)
        if not (self.person_present_acknowledged or self.lab_mode or self.operational_mode):
            raise ChamberSafetyError(
                "Physical chamber requires acknowledging that a person is present, "
                "or enabling supervised operational or isolated lab mode")
        authorization = hil_authorization_from_env(self.hil_environment())
        self._validate_h02(authorization)
        return authorization

    def _validate_h02(self, authorization: HilAuthorization) -> None:
        """Verify the signed permit now, so mistakes surface at save, not at start."""
        environment = self.h02_environment()
        if not environment:
            return
        from chamber_web.hil.supervised_profile import load_supervised_permit
        permit = load_supervised_permit(environment)
        if permit is None or not self.h02_witness.strip():
            raise ChamberSafetyError(
                "H02 needs the permit file, the site public key and a witness name")
        data = permit.data
        if (data["chamber_id"], data["serial_number"]) != (
                authorization.chamber_id, authorization.expected_serial):
            raise ChamberSafetyError(
                "H02 permit chamber ID/serial does not match this chamber configuration")
        low, high = data["temperature_min_c"], data["temperature_max_c"]
        if not (authorization.temperature_min_c <= low and
                high <= authorization.temperature_max_c):
            raise ChamberSafetyError(
                "H02 permit temperature range is wider than the software envelope")
        for name, value in (("GUI", environment["CHAMBER_GUI_COMMIT"]),
                            ("driver", environment["CHAMBER_DRIVER_COMMIT"])):
            expected = data["gui_commit" if name == "GUI" else "driver_commit"]
            if value != expected:
                raise ChamberSafetyError(
                    f"H02 permit {name} commit does not match this installation "
                    f"(permit {expected[:12]}, installed {value[:12] or 'unknown'})")
        installed_gui = detect_gui_commit()
        installed_driver = detect_driver_commit()
        for name, installed, expected in (
            ("GUI", installed_gui, data["gui_commit"]),
            ("driver", installed_driver, data["driver_commit"]),
        ):
            if installed != expected:
                raise ChamberSafetyError(
                    f"H02 permit {name} commit does not match the verified installed "
                    f"revision (permit {expected[:12]}, installed "
                    f"{installed[:12] or 'unknown/dirty'})")


def settings_from_dict(data: dict) -> ChamberSettings:
    """Strict field mapping from a stored JSON object (raises on bad types)."""
    return ChamberSettings(
        chamber_type=str(data["chamber_type"]),
        chamber_id=str(data["chamber_id"]),
        address=str(data["address"]),
        simulator_port=data.get("simulator_port", 2049),
        expected_serial=str(data["expected_serial"]),
        temperature_min_c=float(data["temperature_min_c"]),
        temperature_max_c=float(data["temperature_max_c"]),
        person_present_acknowledged=data["person_present_acknowledged"] is True,
        lab_mode=data.get("lab_mode", False) is True,
        operational_mode=data.get("operational_mode", False) is True,
        h02_permit_file=str(data.get("h02_permit_file", "")),
        h02_trusted_key=str(data.get("h02_trusted_key", "")),
        h02_witness=str(data.get("h02_witness", "")),
        gui_commit=str(data.get("gui_commit", "")),
        driver_commit=str(data.get("driver_commit", "")),
        saved_by=str(data.get("saved_by", "")),
        saved_at_utc=str(data.get("saved_at_utc", "")),
        label=str(data.get("label", "")),
    )


def settings_path() -> Path:
    return security_directory() / "chamber_settings.json"


def load_settings(path: Path | None = None) -> ChamberSettings | None:
    """Saved settings, or None when nothing was saved. Corrupt files fail closed."""
    path = path or settings_path()
    if not path.exists():
        return None
    try:
        if path.stat().st_size > MAX_SETTINGS_BYTES:
            raise ChamberSafetyError("Chamber settings file exceeds bounded size")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
        settings = settings_from_dict(data)
    except ChamberSafetyError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ChamberSafetyError(
            f"Chamber settings file {path} is unreadable; delete it to return "
            "to simulation") from exc
    return settings


def _write_settings(settings: ChamberSettings, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    payload = json.dumps(asdict(settings), indent=2, sort_keys=True).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)


def save_settings(security, session: str | None, csrf: str | None,
                  admin_password: str, settings: ChamberSettings, *,
                  path: Path | None = None) -> ChamberSettings:
    """Administrator-only, password-confirmed and audited; takes effect on restart."""
    admin = security.reauthenticate_admin(session, csrf, admin_password)
    try:
        settings.validate()
    except ChamberSafetyError as exc:
        security.audit(admin, "chamber.settings.save", "DENIED", detail=str(exc))
        raise
    stamped = ChamberSettings(**{
        **asdict(settings),
        "saved_by": admin.username,
        "saved_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    _write_settings(stamped, path or settings_path())
    detail = (f"{stamped.chamber_type} {stamped.chamber_id}" if stamped.is_simulated else
              f"{stamped.chamber_type} {stamped.chamber_id} {stamped.address} "
              f"serial {stamped.expected_serial} "
              f"{stamped.temperature_min_c}..{stamped.temperature_max_c} C "
              f"mode={'operational' if stamped.operational_mode else 'isolated-lab' if stamped.lab_mode else 'supervised-h02-or-manual'}")
    security.audit(admin, "chamber.settings.save", "SUCCESS",
                   chamber_id=None if stamped.is_simulated
                   else stamped.chamber_id, detail=detail)
    return stamped


def effective_hil_environment(env: Mapping[str, str],
                              path: Path | None = None) -> tuple[Mapping[str, str], str]:
    """Environment for ``hil_authorization_from_env`` and a source label.

    Explicit ``CHAMBER_HIL_*`` process variables take precedence; otherwise the
    administrator-saved settings are used; otherwise simulation.
    """
    if any(env.get(key, "").strip() for key in _HIL_ENV_KEYS):
        return env, "environment"
    settings = load_settings(path)
    if settings is None or settings.chamber_type == "simulator":
        return env, "default"
    # Explicit CHAMBER_H02_* / CHAMBER_LAB_* variables in the process still win.
    saved_h02 = {key: value for key, value in settings.h02_environment().items()
                 if not env.get(key, "").strip()}
    saved_lab = {key: value for key, value in settings.lab_environment().items()
                 if not env.get(key, "").strip()}
    return {**env, **settings.hil_environment(), **saved_h02,
            **saved_lab}, "chamber settings"
