"""Trusted process-owned locations of persistent application data.

Kept free of NiceGUI imports so offline maintenance (backup/restore) can
resolve them without registering any web page.
"""
from __future__ import annotations

import os
from pathlib import Path


def profile_database_path() -> Path:
    """Profile store; never a user/browser-selected pathname."""
    configured = os.environ.get("CHAMBER_PROFILE_DB")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        from chamber_web.windows_runtime import state_dir
        return state_dir() / "profiles.sqlite3"
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / (
        "climate-chamber/profiles.sqlite3"
    )


def folder_database_path(profile_db: Path) -> Path:
    """Folders live next to the profile database, in their own file."""
    return profile_db.with_name(profile_db.stem + ".folders.sqlite3")
