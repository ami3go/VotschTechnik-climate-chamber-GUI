"""MC-05: administrator-maintained list of chambers (``chambers.json``).

Each entry is a :class:`ChamberSettings` record validated with exactly the same
rules as the legacy single-chamber settings. The file is private (0600),
bounded, written atomically, and never edited from a browser except through
the password-confirmed, audited chamber registry.

The first time a catalogue is needed and ``chambers.json`` does not exist, a
legacy ``chamber_settings.json`` describing a physical chamber is migrated
into it, so existing installations keep their chamber.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.hil.chamber_settings import (
    ChamberSettings, load_settings, settings_from_dict, settings_path,
)
from chamber_web.security.paths import security_directory

SCHEMA = 1
MAX_CATALOG_BYTES = 256 * 1024


def catalog_path() -> Path:
    return security_directory() / "chambers.json"


def load_catalog(path: Path | None = None, *,
                 legacy_path: Path | None = None) -> tuple[list[ChamberSettings], bool]:
    """Stored chambers and whether they came from the legacy settings file.

    A missing file is an empty catalogue (after optional migration). A
    corrupt or oversized file raises: the registry then refuses to change the
    catalogue rather than overwrite it.
    """
    path = path or catalog_path()
    if not path.exists():
        legacy = load_settings(legacy_path or settings_path())
        if legacy is not None and not legacy.is_simulated:
            return [legacy], True
        return [], False
    try:
        if path.stat().st_size > MAX_CATALOG_BYTES:
            raise ChamberSafetyError("Chamber catalogue exceeds bounded size")
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("schema") != SCHEMA
                or not isinstance(data.get("chambers"), list)):
            raise ValueError("unexpected catalogue structure")
        entries = []
        for raw in data["chambers"]:
            if not isinstance(raw, dict):
                raise ValueError("chamber entry is not an object")
            entries.append(settings_from_dict(raw))
    except ChamberSafetyError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ChamberSafetyError(
            f"Chamber catalogue {path} is unreadable ({type(exc).__name__}); "
            "fix or remove it") from exc
    ids = [entry.chamber_id for entry in entries]
    if len(ids) != len(set(ids)):
        raise ChamberSafetyError("Chamber catalogue contains duplicate chamber ids")
    return entries, False


def save_catalog(entries: list[ChamberSettings], path: Path | None = None) -> None:
    path = path or catalog_path()
    ids = [entry.chamber_id for entry in entries]
    if len(ids) != len(set(ids)):
        raise ChamberSafetyError("Duplicate chamber ids")
    payload = json.dumps({"schema": SCHEMA, "chambers": [asdict(e) for e in entries]},
                         indent=2, sort_keys=True).encode("utf-8")
    if len(payload) > MAX_CATALOG_BYTES:
        raise ChamberSafetyError("Chamber catalogue exceeds bounded size")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)
