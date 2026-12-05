"""Pinned, local Lucide icon registry for the NiceGUI application.

Quasar's QIcon remains the rendering primitive, but every icon is an img:
URL pointing to a vendored Lucide SVG. No Material font or remote CDN is used.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

LUCIDE_VERSION = "1.88.0"
LUCIDE_ASSET_DIR = Path(__file__).parent / "assets" / "lucide"
LUCIDE_URL_PREFIX = "/_lucide/"

# Explicit compatibility map for the Material/Quasar identifiers previously
# used by the GUI. Values are filenames from the pinned Lucide distribution.
ICON_ALIASES: dict[str, str] = {
    "account_tree": "folder-tree",
    "add": "plus",
    "admin_panel_settings": "shield-check",
    "arrow_downward": "arrow-down",
    "arrow_forward": "arrow-right",
    "arrow_upward": "arrow-up",
    "block": "ban",
    "cancel": "circle-x",
    "check_circle": "circle-check",
    "cloud_off": "cloud-off",
    "content_copy": "copy",
    "create_new_folder": "folder-plus",
    "dashboard": "layout-dashboard",
    "delete": "trash",
    "delete_outline": "trash",
    "delete_sweep": "trash",
    "description": "file-text",
    "drive_file_move": "folder-input",
    "drive_file_rename_outline": "file-pen",
    "edit_note": "file-pen",
    "error": "circle-exclamation-point",
    "extension": "puzzle",
    "fact_check": "clipboard-check",
    "filter_list": "funnel",
    "folder": "folder",
    "folder_delete": "folder-x",
    "folder_special": "folder-tree",
    "group_add": "user-plus",
    "health_and_safety": "shield-check",
    "help": "circle-question-mark",
    "history": "clock-arrow-up",
    "inbox": "inbox",
    "lan": "network",
    "list_alt": "list",
    "lock": "lock",
    "lock_open": "lock-open",
    "lock_reset": "key-round",
    "logout": "log-out",
    "manage_accounts": "user-round",
    "menu_book": "book-open",
    "open_in_new": "external-link",
    "pause": "pause",
    "person": "user-round",
    "person_add": "user-plus",
    "pin": "pin",
    "play_arrow": "play",
    "play_circle": "circle-play",
    "play_circle_outline": "circle-play",
    "portable_wifi_off": "wifi-off",
    "power_settings_new": "power",
    "precision_manufacturing": "factory",
    "refresh": "refresh-cw",
    "restore": "rotate-ccw",
    "save": "save",
    "science": "flask-conical",
    "search": "search",
    "security": "shield-check",
    "settings": "settings",
    "show_chart": "chart-line",
    "stop": "square",
    "storage": "database",
    "swap_horiz": "arrow-left-right",
    "thermostat": "thermometer",
    "travel_explore": "compass",
    "undo": "undo-2",
    "upload": "upload",
    "update": "refresh-cw",
    "verified_user": "badge-check",
    "visibility": "eye",
    "wifi_find": "radar",
    "download": "download",
}

LUCIDE_ICON_FILES = frozenset({
    "arrow-down", "arrow-left-right", "arrow-right", "arrow-up",
    "badge-check", "ban", "book-open", "chart-line", "circle-check",
    "circle-exclamation-point", "circle-play", "circle-question-mark", "clipboard-check",
    "circle-x", "clock-arrow-up", "cloud-off", "compass", "copy",
    "database", "download", "external-link", "eye", "factory", "file-pen",
    "file-text", "flask-conical", "folder", "folder-input", "folder-plus",
    "folder-tree", "folder-x", "funnel", "inbox", "key-round",
    "layout-dashboard", "list", "lock", "lock-open", "log-out", "network",
    "pause", "pin", "play", "plus", "power", "puzzle", "radar",
    "refresh-cw", "rotate-ccw", "save", "search", "settings",
    "shield-check", "square", "thermometer", "trash", "undo-2", "upload",
    "user-plus", "user-round", "wifi-off",
})


def lucide_icon(name: str) -> str:
    """Return a validated Quasar img: icon URL for a legacy or Lucide key.

    Only names in the explicit compatibility map or pinned asset registry are
    accepted. This prevents dynamic values from becoming arbitrary image URLs.
    """
    if not isinstance(name, str) or not name:
        raise ValueError("Lucide icon name must be a non-empty string")
    filename = ICON_ALIASES.get(name, name)
    if filename not in LUCIDE_ICON_FILES:
        raise ValueError(f"Unknown Lucide icon key: {name!r}")
    return f"img:{LUCIDE_URL_PREFIX}{filename}.svg"


def register_lucide_assets(nicegui_app: Any) -> None:
    """Mount the vendored SVG directory once on the NiceGUI/FastAPI app."""
    if not LUCIDE_ASSET_DIR.is_dir():
        raise RuntimeError(f"Lucide asset directory is missing: {LUCIDE_ASSET_DIR}")
    if not getattr(nicegui_app, "_chamber_lucide_assets_registered", False):
        nicegui_app.add_static_files(LUCIDE_URL_PREFIX.rstrip("/"), str(LUCIDE_ASSET_DIR))
        setattr(nicegui_app, "_chamber_lucide_assets_registered", True)
