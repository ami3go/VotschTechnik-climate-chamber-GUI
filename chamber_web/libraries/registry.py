"""Profile library plugin registry.

A profile library supplies researched test standards and method templates for
the Profiles page (e.g. the automotive temperature standards library). It is
loaded like a driver adapter: bundled first-party libraries from ``plugins/``
by default, third-party ones only when allow-listed in
``CHAMBER_LIBRARY_PLUGINS``. A library that fails to load is listed as
unavailable; the Profiles page keeps working without it.

The host never trusts a library with safety: every draft a library returns
must carry the unapproved-template marker, so it can only run after an
operator reviews it and saves it as a new profile. A draft without the marker
is refused here.
"""
from __future__ import annotations

import importlib
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from chamber_web import plugin_support
from chamber_web.domain.profile import is_unapproved_automotive_template

LIBRARY_GROUP = "chamber_web.profile_libraries"
LIBRARY_ALLOWLIST_ENV = "CHAMBER_LIBRARY_PLUGINS"
# Version of the contract below; a library built for another version is refused.
LIBRARY_API_VERSION = 1
_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

BUNDLED_LIBRARIES = {
    # key: (plugins/ folder, module, attribute, distribution name)
    "automotive": ("automotive_standards", "chamber_library_automotive.library",
                   "library_spec", "chamber-library-automotive"),
}


class LibraryError(ValueError):
    """A library is malformed or returned something the host refuses."""


@dataclass(frozen=True)
class ProfileLibrarySpec:
    """Method-template library contract, version 1.

    ``standards()`` / ``methods()`` return records with the attributes the
    Profiles page reads (standard: id, standard, category, method_ids;
    method: id, method, can_make_draft, source_url, ...). The three draft
    builders return ``EditorDraft`` objects.
    """
    key: str
    label: str
    api_version: int
    standards: Callable[[], Any]
    methods: Callable[[], Any]
    recipe_for: Callable[[str], Any]
    candidate_draft: Callable[..., Any]
    parametric_draft: Callable[..., Any]
    partial_method_ids: frozenset = frozenset()
    assess_partial_coverage: Callable[..., Any] | None = None
    partial_candidate_draft: Callable[..., Any] | None = None
    # Optional generic test-family methods for standards without extracted ones:
    # method records, and {standard id: (method id, ...)}.
    generic_methods: Callable[[], Any] | None = None
    generic_methods_by_standard: Callable[[], Any] | None = None
    description: str = ""
    # Set by the HOST from installed metadata, never trusted from the plugin.
    source: str = "plugin"
    package: str = ""
    version: str = ""
    commit: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not _KEY.fullmatch(self.key):
            raise LibraryError("Library key must be 1-32 lowercase letters, digits, _ or -")
        if not isinstance(self.label, str) or not self.label.strip():
            raise LibraryError("Library label is required")
        if self.api_version != LIBRARY_API_VERSION:
            raise LibraryError(f"Library targets API {self.api_version!r}; "
                               f"this GUI provides API {LIBRARY_API_VERSION}")
        required = (self.standards, self.methods, self.recipe_for,
                    self.candidate_draft, self.parametric_draft)
        if not all(callable(item) for item in required):
            raise LibraryError("Library spec is malformed")
        if not isinstance(self.partial_method_ids, frozenset):
            raise LibraryError("partial_method_ids must be a frozenset")
        if self.partial_method_ids and not (callable(self.assess_partial_coverage)
                                            and callable(self.partial_candidate_draft)):
            raise LibraryError("Partial methods need coverage and draft functions")
        generic = (self.generic_methods, self.generic_methods_by_standard)
        if any(item is not None for item in generic) and not all(map(callable, generic)):
            raise LibraryError("Generic methods need both the records and the standard map")


def _checked(draft):
    """Host-side gate: library drafts must stay unapproved templates."""
    from chamber_web.services.profile_editor import EditorDraft
    if not isinstance(draft, EditorDraft):
        raise LibraryError("Library returned something that is not an editor draft")
    if not is_unapproved_automotive_template(draft.profile):
        raise LibraryError("Library draft is not marked as an unapproved template; refused")
    return draft


class ProfileLibrary:
    """What the Profiles page uses: the spec with every draft checked by the host."""

    def __init__(self, spec: ProfileLibrarySpec):
        self.spec = spec
        self.key, self.label = spec.key, spec.label
        self.partial_method_ids = spec.partial_method_ids

    def standards(self):
        return tuple(self.spec.standards())

    def methods(self):
        return tuple(self.spec.methods())

    def generic_methods(self):
        return tuple(self.spec.generic_methods()) if self.spec.generic_methods else ()

    def generic_methods_by_standard(self):
        if self.spec.generic_methods_by_standard is None:
            return {}
        return dict(self.spec.generic_methods_by_standard())

    def recipe_for(self, method_id: str):
        return self.spec.recipe_for(method_id)

    def candidate_draft(self, *args, **kwargs):
        return _checked(self.spec.candidate_draft(*args, **kwargs))

    def parametric_draft(self, *args, **kwargs):
        return _checked(self.spec.parametric_draft(*args, **kwargs))

    def assess_partial_coverage(self, *args, **kwargs):
        if self.spec.assess_partial_coverage is None:
            raise LibraryError("This library has no partial methods")
        return self.spec.assess_partial_coverage(*args, **kwargs)

    def partial_candidate_draft(self, *args, **kwargs):
        if self.spec.partial_candidate_draft is None:
            raise LibraryError("This library has no partial methods")
        return _checked(self.spec.partial_candidate_draft(*args, **kwargs))


@dataclass(frozen=True)
class UnavailableLibrary:
    name: str
    source: str
    error: str


class LibraryRegistry:
    # Exposed so pages can describe plugins without importing this module.
    plugin_group = LIBRARY_GROUP
    allowlist_env = LIBRARY_ALLOWLIST_ENV

    def __init__(self, *, bundled: bool = True):
        self._lock = threading.Lock()
        self._specs: dict[str, ProfileLibrarySpec] = {}
        self._unavailable: list[UnavailableLibrary] = []
        if bundled:
            self.load_bundled()

    def available(self) -> tuple[ProfileLibrarySpec, ...]:
        with self._lock:
            return tuple(self._specs.values())

    def unavailable(self) -> tuple[UnavailableLibrary, ...]:
        with self._lock:
            return tuple(self._unavailable)

    def library(self, key: str) -> ProfileLibrary | None:
        with self._lock:
            spec = self._specs.get(key)
        return ProfileLibrary(spec) if spec is not None else None

    def register(self, spec: ProfileLibrarySpec) -> None:
        if not isinstance(spec, ProfileLibrarySpec):
            raise LibraryError("Not a ProfileLibrarySpec")
        with self._lock:
            if spec.key in self._specs:
                raise LibraryError(f"Library key {spec.key!r} is already registered")
            self._specs[spec.key] = spec

    def _load(self, name: str, loader: Callable[[], Any], source: str,
              info: Callable[[], plugin_support.PackageInfo]) -> None:
        try:
            loaded = loader()
            spec = loaded() if callable(loaded) and not isinstance(
                loaded, ProfileLibrarySpec) else loaded
            if not isinstance(spec, ProfileLibrarySpec):
                raise LibraryError("entry point must return a ProfileLibrarySpec")
            package = info()
            self.register(replace(spec, source=source, package=package.package,
                                  version=package.version, commit=package.commit))
        except Exception as exc:  # isolate any library failure
            with self._lock:
                self._unavailable.append(UnavailableLibrary(
                    name, source, f"{type(exc).__name__}: {exc}"))

    def load_bundled(self) -> None:
        plugin_support.ensure_bundled_paths(v[0] for v in BUNDLED_LIBRARIES.values())
        for name, (_folder, module_name, attr, dist_name) in BUNDLED_LIBRARIES.items():
            with self._lock:
                if name in self._specs:
                    continue
            source = plugin_support.bundled_source(module_name)

            def load(module_name=module_name, attr=attr):
                return getattr(importlib.import_module(module_name), attr)

            def info(dist_name=dist_name, module_name=module_name, source=source):
                return plugin_support.bundled_info(dist_name, module_name, source)

            self._load(name, load, source, info)

    def load_plugins(self, allowlist: str | None = None, *, entry_points=None) -> None:
        raw = os.environ.get(LIBRARY_ALLOWLIST_ENV, "") if allowlist is None else allowlist
        allowed = set(plugin_support.allowlist_from(raw))
        if not allowed:
            return
        if entry_points is None:
            from importlib.metadata import entry_points as _entry_points
            entry_points = _entry_points(group=LIBRARY_GROUP)
        found = set()
        for point in entry_points:
            if point.name not in allowed:
                continue
            found.add(point.name)
            with self._lock:
                already = point.name in self._specs
            if point.name in BUNDLED_LIBRARIES and already:
                continue
            self._load(point.name, point.load, f"plugin:{point.name}",
                       lambda point=point: plugin_support.dist_info(
                           getattr(point, "dist", None)))
        for name in sorted(allowed - found):
            with self._lock:
                self._unavailable.append(UnavailableLibrary(
                    name, f"plugin:{name}", "allow-listed but not installed"))


def library_allowlist() -> tuple[str, ...]:
    return plugin_support.allowlist_from(os.environ.get(LIBRARY_ALLOWLIST_ENV, ""))


_default: LibraryRegistry | None = None
_default_lock = threading.Lock()


def default_library_registry() -> LibraryRegistry:
    """Process-wide registry: bundled plus allow-listed libraries (loaded once)."""
    global _default
    with _default_lock:
        if _default is None:
            registry = LibraryRegistry()
            registry.load_plugins()
            _default = registry
        return _default
