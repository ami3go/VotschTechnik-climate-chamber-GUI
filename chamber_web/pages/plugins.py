"""Plugins page: chamber driver adapters and profile libraries (administrators only).

Read-only apart from "Check for updates", which only compares versions with a
published index; nothing here imports, enables or installs a plugin. Pages
must not import ``chamber_web.adapters`` (architecture boundary): the adapter
and library registries are handed in by the composition root.
See docs/PLUGINS_TAB_PLAN.md for the enable/disable and update phases.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass

from nicegui import ui

from chamber_web.icons import lucide_icon

from chamber_web import plugin_support, plugin_updates
from chamber_web.security.auth import AuthenticationError, AuthorizationError, Role
from chamber_web.security.guards import Permission
from chamber_web.security.nicegui import (
    current_actor,
    get_security,
    require_authenticated_page,
    require_browser_permission,
)

_LOG = logging.getLogger(__name__)
_DENIED = (AuthenticationError, AuthorizationError)
ADAPTER_KIND = "driver adapter"
LIBRARY_KIND = "profile library"


@dataclass(frozen=True)
class ChamberUse:
    chamber_id: str
    label: str
    online: bool


@dataclass(frozen=True)
class PluginRow:
    key: str
    label: str
    status: str          # "loaded" | "unavailable" | "installed, disabled"
    kind: str            # "hardware" | "simulation" | "library" | ""
    source: str
    package: str = ""
    version: str = ""
    commit: str = ""
    driver: str = ""     # vendor driver "name version @ commit", if declared
    discovery: bool = False
    description: str = ""
    error: str = ""
    chambers: tuple[ChamberUse, ...] = ()


def _driver_text(name: str) -> str:
    if not name:
        return ""
    info = plugin_support.distribution_info(name)
    if info is None:
        return f"{name} (not installed)"
    text = f"{info.package or name} {info.version}".strip()
    return f"{text} @ {info.commit[:12]}" if info.commit else text


def _disabled_rows(group: str, seen: set[str], entry_points) -> list[PluginRow]:
    """Installed but not enabled: metadata only, never imported."""
    return [PluginRow(key=point.name, label=point.name, status="installed, disabled",
                      kind="", source=f"plugin:{point.name}", package=point.package,
                      version=point.version, description=point.target)
            for point in plugin_support.installed_entry_points(group, entry_points)
            if point.name not in seen]


def plugin_rows(adapters, slots=(), *, entry_points=None) -> list[PluginRow]:
    """Driver adapters, as plain data (unit-testable, no UI)."""
    uses: dict[str, list[ChamberUse]] = {}
    for slot in slots:
        uses.setdefault(slot.adapter_key, []).append(
            ChamberUse(slot.chamber_id, slot.label, bool(slot.online)))
    rows = [
        PluginRow(key=spec.key, label=spec.label, status="loaded",
                  kind="hardware" if spec.physical else "simulation",
                  source=spec.source, package=spec.package, version=spec.version,
                  commit=spec.commit, driver=_driver_text(spec.driver_distribution),
                  discovery=spec.discover is not None, description=spec.description,
                  chambers=tuple(uses.get(spec.key, ())))
        for spec in adapters.available()
    ]
    for missing in adapters.unavailable():
        rows.append(PluginRow(key=missing.name, label=missing.name, status="unavailable",
                              kind="", source=missing.source, error=missing.error,
                              chambers=tuple(uses.get(missing.name, ()))))
    rows += _disabled_rows(adapters.plugin_group, {r.key for r in rows}, entry_points)
    return rows


def library_rows(libraries, *, entry_points=None) -> list[PluginRow]:
    """Profile libraries, as plain data."""
    rows = []
    for spec in libraries.available():
        try:
            generic = len(tuple(spec.generic_methods())) if spec.generic_methods else 0
            counts = (f"{len(tuple(spec.standards()))} standards · "
                      f"{len(tuple(spec.methods()))} methods · "
                      f"{generic} generic test-family profiles. ")
        except Exception as exc:  # a broken library must not break this page
            counts = f"Could not read contents ({type(exc).__name__}). "
        rows.append(PluginRow(key=spec.key, label=spec.label, status="loaded",
                              kind="library", source=spec.source, package=spec.package,
                              version=spec.version, commit=spec.commit,
                              description=counts + spec.description))
    for missing in libraries.unavailable():
        rows.append(PluginRow(key=missing.name, label=missing.name, status="unavailable",
                              kind="", source=missing.source, error=missing.error))
    rows += _disabled_rows(libraries.plugin_group, {r.key for r in rows}, entry_points)
    return rows


def running_versions(adapter_rows, lib_rows) -> list[tuple[str, str, str]]:
    """``(key, kind, version)`` of every loaded plugin, for the update check."""
    return ([(r.key, ADAPTER_KIND, r.version) for r in adapter_rows if r.status == "loaded"]
            + [(r.key, LIBRARY_KIND, r.version) for r in lib_rows if r.status == "loaded"])


_STATUS_STYLE = {"loaded": ("check_circle", "text-positive"),
                 "unavailable": ("error", "text-negative"),
                 "installed, disabled": ("block", "text-grey-7")}
_KIND_COLOUR = {"hardware": "orange", "simulation": "blue", "library": "purple"}
_UPDATE_STYLE = {"update available": "text-orange-9", "up to date": "text-positive",
                 "newer than index": "text-grey-7", "not in index": "text-grey-7",
                 "version unknown": "text-grey-7"}


def _render_row(row: PluginRow) -> None:
    icon, colour = _STATUS_STYLE.get(row.status, ("help", ""))
    with ui.card().classes("w-full").props(f'aria-label="Plugin {row.key}"'):
        with ui.row().classes("items-center gap-2"):
            ui.icon(lucide_icon("menu_book" if row.kind == "library" else "extension"), size="1.5em").props('aria-hidden="true"')
            ui.label(row.label).classes("text-h6")
            ui.badge(row.key, color="grey-7")
            if row.kind:
                ui.badge(row.kind, color=_KIND_COLOUR.get(row.kind, "grey"))
            with ui.row().classes(f"items-center gap-1 {colour}"):
                ui.icon(lucide_icon(icon)).props('aria-hidden="true"')
                ui.label(row.status).classes("text-sm")
        details = [f"Source: {row.source}"]
        if row.package or row.version:
            details.append(f"Package: {row.package or '—'} {row.version}".rstrip())
        if row.commit:
            details.append(f"Commit: {row.commit[:12]}")
        if row.driver:
            details.append(f"Driver: {row.driver}")
        if row.status == "loaded" and row.kind in ("hardware", "simulation"):
            details.append("Network discovery: " + ("yes" if row.discovery else "no"))
        ui.label(" · ".join(details)).classes("text-sm")
        if row.description:
            ui.label(row.description).classes("text-xs text-grey-7")
        if row.error:
            ui.label(row.error).classes("text-sm text-negative")
        if row.chambers:
            used = ", ".join(f"{c.label} ({c.chamber_id}, {'online' if c.online else 'offline'})"
                             for c in row.chambers)
            ui.label(f"Used by: {used}").classes("text-sm")
        elif row.status == "loaded" and row.kind in ("hardware", "simulation"):
            ui.label("Not used by any chamber").classes("text-xs text-grey-7")


def _render_report(report: plugin_updates.UpdateReport) -> None:
    count = report.updates_available
    ui.label(f"Checked {report.checked_at_utc} against {report.source}: "
             + (f"{count} update{'s' if count != 1 else ''} available."
                if count else "no plugin updates available.")).classes(
                    "text-sm text-weight-medium")
    for item in report.plugins:
        latest = f" → {item.latest}" if item.latest and item.state == "update available" else ""
        current = item.current or "unversioned"
        text = f"{item.key} ({item.kind}) {current}{latest}: {item.state}"
        ui.label(text + (f" — {item.notes}" if item.notes else "")).classes(
            f"text-sm {_UPDATE_STYLE.get(item.state, '')}")
    driver = report.driver
    if driver is not None:

        def short(sha: str) -> str:
            return sha[:12] if sha else "—"

        ui.label(f"{driver.name}: installed {short(driver.installed)} · reviewed pin "
                 f"{short(driver.pinned)} · upstream {short(driver.upstream)} — "
                 f"{driver.state}").classes("text-sm")
    for error in report.errors:
        ui.label(error).classes("text-sm text-negative")
    ui.label("Checking never installs anything. Updating a hardware driver needs the "
             "compatibility test and H01 requalification before physical use.").classes(
                 "text-xs text-grey-7")


def register_plugins_page(*, registry_provider: Callable, dashboard_provider: Callable,
                          library_provider: Callable) -> None:

    @ui.page("/plugins")
    def plugins_page() -> None:
        if not require_authenticated_page():
            return
        actor = current_actor()
        if actor is None or actor.role is not Role.ADMIN:
            ui.navigate.to("/")
            return
        from chamber_web.ui_pages import page_frame

        registry = registry_provider()
        libraries = library_provider()
        state = {"checking": False}

        async def check_for_updates() -> None:
            if state["checking"]:
                return
            try:
                checker = require_browser_permission(Permission.SETTINGS)
            except _DENIED:
                ui.notify("Administrator session expired or access denied", color="negative")
                return
            state["checking"] = True
            check_button.disable()
            report_box.clear()
            with report_box:
                ui.label("Checking for updates…").classes("text-sm")
            try:
                running = running_versions(plugin_rows(registry.adapters, ()),
                                           library_rows(libraries))
                installed = plugin_support.distribution_info(
                    plugin_updates.DRIVER_DISTRIBUTION)
                report = await asyncio.wait_for(asyncio.to_thread(
                    plugin_updates.check_updates, running,
                    source=plugin_updates.update_source(),
                    driver_installed=installed.commit if installed else ""),
                    timeout=3 * plugin_updates.TIMEOUT_S)
            except asyncio.TimeoutError:
                report = None
                message = "Update check timed out."
            except Exception:
                _LOG.exception("Plugin update check failed")
                report = None
                message = "Update check failed; see the server log."
            finally:
                state["checking"] = False
                check_button.enable()
            get_security().audit(checker, "plugin.update_check",
                                 "SUCCESS" if report and not report.errors else "FAILED",
                                 detail=(f"{report.updates_available} available"
                                         if report else message))
            report_box.clear()
            with report_box:
                if report is None:
                    ui.label(message).classes("text-sm text-negative")
                else:
                    _render_report(report)
                    ui.notify(f"{report.updates_available} plugin update(s) available"
                              if report.updates_available else "Plugins are up to date",
                              color="warning" if report.updates_available else "positive")

        with page_frame("/plugins", dashboard_provider(), title="Plugins"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("Plugins").classes("panel-heading")
                check_button = ui.button("Check for updates", icon=lucide_icon("update"),
                                         on_click=check_for_updates).props(
                                             "unelevated no-caps").mark("check-updates")
            ui.label("Chamber drivers and profile libraries are plugins. A plugin that fails "
                     "to load affects only what uses it. Any change to a hardware driver "
                     "needs H01 requalification before physical use.").classes(
                         "demo-banner w-full")
            report_box = ui.column().classes("panel gap-1 w-full")
            report_box.set_visibility(True)
            with report_box:
                source = plugin_updates.update_source()
                ui.label("Update source: " + (source or f"switched off "
                                              f"({plugin_updates.UPDATE_INDEX_ENV}=off)")
                         ).classes("text-xs text-grey-7")

            @ui.refreshable
            def render_rows() -> None:
                ui.label("Chamber drivers").classes("text-subtitle1 q-mt-sm")
                allowed = plugin_support.allowlist_from_env(registry.adapters.allowlist_env)
                ui.label(f"Third-party drivers enabled by {registry.adapters.allowlist_env}: "
                         + (", ".join(allowed) if allowed else "none")).classes(
                             "text-xs text-grey-7")
                with ui.column().classes("w-full gap-2"):
                    for row in plugin_rows(registry.adapters, registry.slots()):
                        _render_row(row)
                ui.label("Profile libraries").classes("text-subtitle1 q-mt-md")
                allowed = plugin_support.allowlist_from_env(libraries.allowlist_env)
                ui.label(f"Third-party libraries enabled by {libraries.allowlist_env}: "
                         + (", ".join(allowed) if allowed else "none")).classes(
                             "text-xs text-grey-7")
                with ui.column().classes("w-full gap-2"):
                    for row in library_rows(libraries):
                        _render_row(row)

            render_rows()
            ui.timer(5.0, render_rows.refresh)
            ui.label("Bundled plugins ship with the GUI in plugins/. An installed newer "
                     "copy of a bundled plugin takes precedence after a restart. Enabling, "
                     "disabling and installing updates from this page are planned (see "
                     "docs/PLUGINS_TAB_PLAN.md).").classes("text-xs text-grey-7")
