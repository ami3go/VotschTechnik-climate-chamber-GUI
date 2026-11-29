"""Administrator switch for physical chambers on a LAN server.

``CHAMBER_HIL_ALLOW_LAN`` defaults to allowed. An administrator can change it
on the Admin page at runtime (saved under the security directory, survives
restarts). A process environment value of ``0`` is a hard server lock that
the browser cannot override.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.security.paths import security_directory

ENV_ALLOW_LAN = "CHAMBER_HIL_ALLOW_LAN"


def lan_setting_path() -> Path:
    return security_directory() / "server_settings.json"


def env_locked_off(process_env: Mapping[str, str]) -> bool:
    return process_env.get(ENV_ALLOW_LAN, "").strip() == "0"


def load_allow_lan(path: Path | None = None) -> bool | None:
    """Stored administrator choice, or None when never saved. Corrupt fails closed."""
    path = path or lan_setting_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False
    value = data.get("allow_lan") if isinstance(data, dict) else None
    return value if isinstance(value, bool) else False


def save_allow_lan(allow: bool, saved_by: str, path: Path | None = None) -> None:
    if type(allow) is not bool:
        raise ChamberSafetyError("LAN switch must be on or off")
    path = path or lan_setting_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "allow_lan": allow, "saved_by": saved_by,
        "saved_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, indent=2).encode("utf-8")
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def effective_allow_lan(process_env: Mapping[str, str], path: Path | None = None) -> str:
    """The ``CHAMBER_HIL_ALLOW_LAN`` value to apply now: ``"0"`` or ``"1"``.

    Environment ``0`` always wins; otherwise the administrator's saved choice;
    otherwise the environment value (default ``1``).
    """
    if env_locked_off(process_env):
        return "0"
    stored = load_allow_lan(path)
    if stored is not None:
        return "1" if stored else "0"
    return process_env.get(ENV_ALLOW_LAN, "").strip() or "1"
