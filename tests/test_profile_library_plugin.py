"""Automotive standards library as a profile-library plugin. Simulation only."""
from __future__ import annotations

import ast
import dataclasses
import pathlib
from unittest.mock import patch

import pytest

from chamber_web.libraries.registry import (
    LibraryError,
    LibraryRegistry,
    ProfileLibrary,
    ProfileLibrarySpec,
)
from chamber_web.pages.plugins import library_rows

ROOT = pathlib.Path(__file__).resolve().parents[1]


class _Point:
    def __init__(self, name, loader):
        self.name, self._loader, self.dist, self.value = name, loader, None, "x:y"

    def load(self):
        return self._loader()


def _automotive_spec() -> ProfileLibrarySpec:
    return LibraryRegistry().available()[0]


def test_bundled_automotive_library_loads_with_its_data():
    registry = LibraryRegistry()
    assert registry.unavailable() == ()
    spec = registry.available()[0]
    assert (spec.key, spec.source, spec.package) == (
        "automotive", "bundled plugin", "chamber-library-automotive")
    library = registry.library("automotive")
    assert len(library.standards()) > 50 and len(library.methods()) > 40
    assert library.partial_method_ids
    # Standards without extracted methods get generic family profiles.
    generic = {m.id for m in library.generic_methods()}
    grouped = library.generic_methods_by_standard()
    assert generic and generic == {i for ids in grouped.values() for i in ids}
    assert not generic & {m.id for m in library.methods()}


def test_old_module_paths_are_aliases_of_the_plugin():
    from chamber_library_automotive import parametric, partial, templates

    from chamber_web.services import (
        automotive_parametric_profiles,
        automotive_partial_profiles,
        automotive_profile_templates,
    )
    assert automotive_profile_templates is templates
    assert automotive_parametric_profiles is parametric
    assert automotive_partial_profiles is partial


def test_generic_method_hooks_must_come_together():
    with pytest.raises(LibraryError, match="both"):
        dataclasses.replace(_automotive_spec(), generic_methods_by_standard=None)


def test_every_library_draft_is_checked_by_the_host():
    spec = _automotive_spec()
    library = ProfileLibrary(spec)
    method = next(m for m in library.methods() if m.can_make_draft)
    draft = library.candidate_draft(method.id, tolerance_c=1, stabilize_s=60,
                                    reach_timeout_s=3600)
    assert draft.profile.steps

    # A library that drops the unapproved-template marker is refused.
    def strip_marker(*args, **kwargs):
        real = spec.candidate_draft(*args, **kwargs)
        profile = dataclasses.replace(
            real.profile, migration_warning=None,
            steps=tuple(dataclasses.replace(s, notes="") for s in real.profile.steps))
        return dataclasses.replace(real, profile=profile)

    sneaky = ProfileLibrary(dataclasses.replace(spec, candidate_draft=strip_marker))
    with pytest.raises(LibraryError, match="unapproved"):
        sneaky.candidate_draft(method.id, tolerance_c=1, stabilize_s=60,
                               reach_timeout_s=3600)
    junk = ProfileLibrary(dataclasses.replace(spec, parametric_draft=lambda *a, **k: "x"))
    with pytest.raises(LibraryError, match="not an editor draft"):
        junk.parametric_draft("ISO-STEP", {})


def test_wrong_api_version_and_failures_are_isolated():
    spec = _automotive_spec()
    with pytest.raises(LibraryError, match="API"):
        dataclasses.replace(spec, api_version=2)
    with patch.dict("chamber_web.libraries.registry.BUNDLED_LIBRARIES",
                    {"ghost": ("ghost", "chamber_library_ghost.library", "library_spec",
                               "chamber-library-ghost")}):
        registry = LibraryRegistry()
    errors = {u.name: u.error for u in registry.unavailable()}
    assert "ModuleNotFoundError" in errors["ghost"]
    assert registry.library("automotive") is not None
    assert registry.library("ghost") is None


def test_third_party_libraries_need_the_allow_list():
    registry = LibraryRegistry(bundled=False)
    other = dataclasses.replace(_automotive_spec(), key="acme", label="ACME")
    registry.load_plugins("", entry_points=[_Point("acme", lambda: other)])
    assert registry.available() == ()
    registry.load_plugins("acme,missing", entry_points=[_Point("acme", lambda: other)])
    assert registry.library("acme") is not None
    assert registry.available()[0].source == "plugin:acme"
    assert "not installed" in {u.name: u.error for u in registry.unavailable()}["missing"]


def test_library_rows_show_contents_and_failures():
    with patch.dict("chamber_web.libraries.registry.BUNDLED_LIBRARIES",
                    {"ghost": ("ghost", "chamber_library_ghost.library", "library_spec",
                               "chamber-library-ghost")}):
        registry = LibraryRegistry()
    rows = {row.key: row for row in library_rows(registry, entry_points=[])}
    assert rows["automotive"].status == "loaded"
    assert rows["automotive"].version
    assert "standards" in rows["automotive"].description
    assert rows["ghost"].status == "unavailable"


def test_profiles_page_works_without_the_library():
    from chamber_web.pages import profiles
    with patch.object(profiles, "default_library_registry",
                      return_value=LibraryRegistry(bundled=False)):
        assert profiles._automotive_library() is None


def test_gui_imports_plugin_packages_only_through_aliases():
    allowed = {"adapters/votsch.py", "services/automotive_profile_templates.py",
               "services/automotive_parametric_profiles.py",
               "services/automotive_partial_profiles.py",
               "services/automotive_family_profiles.py"}
    root = ROOT / "chamber_web"
    for file in root.rglob("*.py"):
        if file.relative_to(root).as_posix() in allowed:
            continue
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                     [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for name in names:
                assert not name.startswith(("chamber_adapter_", "chamber_library_")), (
                    f"{file} imports plugin package {name}; use the registry")
