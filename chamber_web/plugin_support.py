"""Shared plumbing for GUI plugins (chamber driver adapters, profile libraries).

Plugins are Python packages. First-party ones are bundled in this repository's
``plugins/`` folder; a newer installed copy takes precedence because bundled
folders are appended to the END of ``sys.path``. Metadata shown to operators
comes from installed package metadata, never from what a plugin claims.
Nothing here derives an import path from user input.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import re
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

BUNDLED_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins"
BUNDLED_SOURCE = "bundled plugin"
INSTALLED_SOURCE = "installed plugin"
_paths_lock = threading.Lock()
_COMMIT = re.compile(r"^[0-9a-f]{7,64}$")


def ensure_bundled_paths(folders: Iterable[str]) -> None:
    """Make fixed in-repo plugin folders importable (no-op when frozen or missing)."""
    with _paths_lock:
        for folder in folders:
            path = BUNDLED_PLUGIN_ROOT / folder
            if path.is_dir() and str(path) not in sys.path:
                sys.path.append(str(path))


@dataclass(frozen=True)
class PackageInfo:
    package: str = ""
    version: str = ""
    commit: str = ""


def dist_info(dist) -> PackageInfo:
    """Name, version and VCS commit (PEP 610 ``direct_url.json``) of a distribution."""
    if dist is None:
        return PackageInfo()
    # Metadata is display-only: unreadable or malformed values become blank.
    try:
        name = str(dist.metadata["Name"] or "")[:128]
        version = str(dist.version or "")[:128]
    except (KeyError, OSError, TypeError, ValueError):
        return PackageInfo()
    commit = ""
    try:
        raw = dist.read_text("direct_url.json")
        if raw and len(raw) < 16 * 1024:
            data = json.loads(raw)
            vcs = data.get("vcs_info") if isinstance(data, dict) else None
            value = vcs.get("commit_id", "") if isinstance(vcs, dict) else ""
            if isinstance(value, str) and _COMMIT.fullmatch(value):
                commit = value
    except (OSError, TypeError, ValueError):
        commit = ""
    return PackageInfo(name, version, commit)


def distribution_info(name: str) -> PackageInfo | None:
    """Installed metadata for a distribution, WITHOUT importing it; None if absent."""
    if not name:
        return None
    from importlib.metadata import PackageNotFoundError, distribution
    try:
        return dist_info(distribution(name))
    except (PackageNotFoundError, ValueError):
        return None


def bundled_source(module_name: str) -> str:
    """Which copy of a bundled plugin Python will import: in-repo or installed."""
    package = module_name.split(".", 1)[0]
    try:
        spec = importlib.util.find_spec(package)
    except (ImportError, ValueError):
        return BUNDLED_SOURCE
    origin = Path(spec.origin).resolve() if spec and spec.origin else None
    if origin is None or BUNDLED_PLUGIN_ROOT in origin.parents:
        return BUNDLED_SOURCE
    return INSTALLED_SOURCE


def bundled_info(dist_name: str, module_name: str, source: str) -> PackageInfo:
    if source == INSTALLED_SOURCE:
        installed = distribution_info(dist_name)
        if installed is not None:
            return installed
    package = importlib.import_module(module_name.split(".", 1)[0])
    version = getattr(package, "__version__", "")
    return PackageInfo(dist_name, version if isinstance(version, str) else "", "")


@dataclass(frozen=True)
class InstalledEntryPoint:
    name: str
    target: str
    package: str
    version: str


def installed_entry_points(group: str, entry_points=None) -> tuple[InstalledEntryPoint, ...]:
    """Every installed entry point in ``group``; nothing is imported."""
    if entry_points is None:
        from importlib.metadata import entry_points as _entry_points
        entry_points = _entry_points(group=group)
    found = []
    for point in entry_points:
        info = dist_info(getattr(point, "dist", None))
        found.append(InstalledEntryPoint(str(point.name)[:64],
                                         str(getattr(point, "value", ""))[:200],
                                         info.package, info.version))
    return tuple(sorted(found, key=lambda p: p.name))


def allowlist_from(raw: str) -> tuple[str, ...]:
    return tuple(sorted({n.strip() for n in raw.split(",") if n.strip()}))


def allowlist_from_env(variable: str) -> tuple[str, ...]:
    """Allow-listed plugin names from a server environment variable."""
    import os
    return allowlist_from(os.environ.get(variable, ""))
