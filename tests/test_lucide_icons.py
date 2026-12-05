"""Regression tests for the pinned, locally bundled Lucide icon system."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from chamber_web.icons import (
    ICON_ALIASES,
    LUCIDE_ASSET_DIR,
    LUCIDE_ICON_FILES,
    LUCIDE_URL_PREFIX,
    LUCIDE_VERSION,
    lucide_icon,
    register_lucide_assets,
)


def test_pinned_registry_matches_all_vendored_svg_assets() -> None:
    assert LUCIDE_VERSION == "1.88.0"
    assert LUCIDE_ASSET_DIR.is_dir()
    expected = {f"{name}.svg" for name in LUCIDE_ICON_FILES}
    actual = {path.name for path in LUCIDE_ASSET_DIR.glob("*.svg")}
    assert actual == expected
    for name in sorted(LUCIDE_ICON_FILES):
        root = ET.parse(LUCIDE_ASSET_DIR / f"{name}.svg").getroot()
        assert root.tag.endswith("svg")
        assert root.attrib.get("viewBox") == "0 0 24 24"
        assert root.attrib.get("stroke") == "currentColor"


def test_every_legacy_alias_resolves_to_a_vendored_icon() -> None:
    assert set(ICON_ALIASES.values()) <= LUCIDE_ICON_FILES
    for legacy_name, filename in ICON_ALIASES.items():
        assert lucide_icon(legacy_name) == f"img:{LUCIDE_URL_PREFIX}{filename}.svg"


def test_direct_lucide_names_are_allowlisted_and_unknown_names_fail() -> None:
    assert lucide_icon("factory") == "img:/_lucide/factory.svg"
    with pytest.raises(ValueError, match="Unknown Lucide icon key"):
        lucide_icon("../outside")
    with pytest.raises(ValueError):
        lucide_icon("")


def test_static_assets_are_registered_once() -> None:
    class FakeNiceGUIApp:
        def __init__(self) -> None:
            self.mounts: list[tuple[str, str]] = []

        def add_static_files(self, url_path: str, local_directory: str) -> None:
            self.mounts.append((url_path, local_directory))

    fake_app = FakeNiceGUIApp()
    register_lucide_assets(fake_app)
    register_lucide_assets(fake_app)
    assert len(fake_app.mounts) == 1
    assert fake_app.mounts[0][0] == LUCIDE_URL_PREFIX.rstrip("/")
    assert Path(fake_app.mounts[0][1]) == LUCIDE_ASSET_DIR


def test_all_nicegui_icon_call_sites_use_the_central_renderer() -> None:
    root = Path(__file__).resolve().parents[1]
    modules = (
        "chamber_web/main.py",
        "chamber_web/ui_pages.py",
        "chamber_web/pages/chambers.py",
        "chamber_web/pages/chamber_config.py",
        "chamber_web/pages/dashboard_profiles.py",
        "chamber_web/pages/plugins.py",
        "chamber_web/pages/profiles.py",
    )
    for relative in modules:
        source = (root / relative).read_text(encoding="utf-8")
        assert not re.search(r"ui\.icon\(\s*(?!lucide_icon\()", source), relative
        assert not re.search(r"\bicon\s*=\s*['\"]", source), relative


def test_profile_tree_nodes_use_local_lucide_urls() -> None:
    from chamber_web.pages.profile_tree import automotive_nodes, library_nodes

    library = library_nodes([], [], {})
    automotive = automotive_nodes([], {}, [])
    assert library["icon"] == lucide_icon("folder_special")
    assert automotive["icon"] == lucide_icon("science")
