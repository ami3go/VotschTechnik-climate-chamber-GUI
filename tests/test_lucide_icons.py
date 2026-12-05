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
        assert not re.search(r"\bicon\s*=\s*(?!lucide_icon\()", source), relative


def test_profile_tree_nodes_use_local_lucide_urls() -> None:
    from chamber_web.pages.profile_tree import automotive_nodes, library_nodes

    library = library_nodes([], [], {})
    automotive = automotive_nodes([], {}, [])
    assert library["icon"] == lucide_icon("folder_special")
    assert automotive["icon"] == lucide_icon("science")



def test_every_profile_tree_node_type_uses_local_lucide_assets() -> None:
    from types import SimpleNamespace

    from chamber_web.pages.profile_tree import automotive_nodes, library_nodes

    folder = SimpleNamespace(folder_id="folder-1", parent_id=None, name="Folder")
    profile = SimpleNamespace(profile_id="profile-1", name="Profile", current_revision=2)
    library = library_nodes([folder], [profile], {"profile-1": "folder-1"})

    method = SimpleNamespace(id="method-1", can_make_draft=True, method="Temperature cycling")
    standard = SimpleNamespace(
        id="standard-1", category="Environmental", method_ids=("method-1",),
        standard="IEC 60068",
    )
    automotive = automotive_nodes([standard], {"method-1": method}, set())

    def collect(node: dict) -> list[str]:
        values = [node["icon"]]
        for child in node.get("children", ()):
            values.extend(collect(child))
        return values

    icons = collect(library) + collect(automotive)
    assert len(icons) == 7
    assert all(value.startswith("img:/_lucide/") for value in icons)


def test_decorative_tree_and_standalone_icons_are_hidden_from_accessibility_tree() -> None:
    root = Path(__file__).resolve().parents[1]
    profiles = (root / "chamber_web/pages/profiles.py").read_text(encoding="utf-8")
    for relative in (
        "chamber_web/main.py",
        "chamber_web/ui_pages.py",
        "chamber_web/pages/chambers.py",
        "chamber_web/pages/dashboard_profiles.py",
        "chamber_web/pages/plugins.py",
        "chamber_web/pages/profiles.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert "aria-hidden=\"true\"" in source or "aria-hidden='true'" in source, relative
    assert "aria-label=\"{tip}\"" in profiles
    assert "button.tooltip(tip)" in profiles
    dashboard = (root / "chamber_web/pages/dashboard_profiles.py").read_text(encoding="utf-8")
    navigation = (root / "chamber_web/ui_pages.py").read_text(encoding="utf-8")
    assert 'aria-label="Reload saved profiles"' in dashboard
    assert 'aria-label="{title}"' in navigation
    assert "aria-hidden=\"true\"" in profiles



def test_documented_icon_callsite_inventory_stays_complete() -> None:
    root = Path(__file__).resolve().parents[1]
    expected = {
        "chamber_web/ui_pages.py": (2, 5, 0, 0, 0),
        "chamber_web/main.py": (3, 16, 0, 0, 0),
        "chamber_web/pages/chambers.py": (2, 12, 0, 0, 0),
        "chamber_web/pages/chamber_config.py": (0, 1, 0, 0, 0),
        "chamber_web/pages/dashboard_profiles.py": (1, 5, 0, 0, 0),
        "chamber_web/pages/plugins.py": (2, 1, 0, 0, 0),
        "chamber_web/pages/profiles.py": (1, 26, 6, 0, 1),
        "chamber_web/pages/profile_tree.py": (0, 0, 0, 7, 0),
    }
    for relative, counts in expected.items():
        source = (root / relative).read_text(encoding="utf-8")
        actual = (
            len(re.findall(r"ui\.icon\s*\(", source)),
            len(re.findall(r"\bicon\s*=", source)),
            len(re.findall(r"\bicon_button\s*\(", source)),
            len(re.findall(r'"icon"\s*:', source)),
            len(re.findall(r"<q-icon", source)),
        )
        assert actual == counts, relative
