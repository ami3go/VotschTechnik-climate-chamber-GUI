"""MC-07: Chambers overview, live add/remove, and the top-bar chamber selector.

Viewing is available to every signed-in role. Adding, removing and retrying
chambers are ADMIN actions: the browser sends only form values; the server
re-authenticates the administrator password, validates the entry with the
same rules as a launch-time chamber, and audits the result (see
``chamber_web.composition.chamber_registry``).
"""
from __future__ import annotations

from typing import Callable

from nicegui import ui

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.hil.chamber_settings import ChamberSettings
from chamber_web.hil.physical import HARD_MAX_C, HARD_MIN_C, MAX_ENVELOPE_SPAN_C
from chamber_web.security.auth import AuthenticationError, AuthorizationError, Role
from chamber_web.security.guards import Permission
from chamber_web.security.nicegui import (
    active_tokens, current_actor, require_authenticated_page, require_browser_permission,
)

_DENIED = (AuthenticationError, AuthorizationError)


def _tile_status(slot) -> tuple[str, str, str]:
    """(state text, temperature text, css colour) for one chamber slot."""
    if not slot.online:
        return "OFFLINE", slot.error or "Not connected", "text-orange-9"
    try:
        view = slot.runtime.dashboard.view()
    except Exception as exc:  # never let one chamber break the overview
        return "UNKNOWN", type(exc).__name__, "text-orange-9"
    temperature = ("—" if view.measured_temperature_c is None
                   else f"{view.measured_temperature_c:.1f} °C")
    if view.setpoint_temperature_c is not None:
        temperature += f" → {view.setpoint_temperature_c:.1f} °C"
    state = f"{view.operation_state.value} · {view.quality.value}"
    colour = "text-green-8" if view.quality.value == "GOOD" else "text-orange-9"
    return state, temperature, colour


def render_chamber_selector(registry_provider: Callable, selected_id: Callable[[], str],
                            select: Callable[[str], None]) -> None:
    """Top-bar chamber picker; choosing reloads the page bound to that chamber."""
    registry = registry_provider()
    options = {slot.chamber_id: f"{slot.label} ({slot.chamber_id})"
               for slot in registry.slots() if slot.online}
    if len(options) < 2:
        return  # nothing to choose; the header already names the chamber
    current = selected_id()

    def change(event) -> None:
        if not require_authenticated_page(touch=False):
            return
        if event.value == current or event.value not in options:
            return
        try:
            select(event.value)
        except ChamberSafetyError as exc:
            ui.notify(str(exc), color="negative")
            return
        ui.navigate.reload()

    ui.select(options, value=current, label="Chamber", on_change=change).props(
        'dense outlined dark options-dark aria-label="Select chamber"').classes(
            "chamber-selector min-w-48")


def register_chambers_page(*, registry_provider: Callable, selected_id: Callable[[], str],
                           select: Callable[[str], None], dashboard_provider: Callable) -> None:

    @ui.page("/chambers")
    def chambers_page() -> None:
        if not require_authenticated_page():
            return
        from chamber_web.ui_pages import page_frame

        registry = registry_provider()
        actor = current_actor()
        is_admin = actor is not None and actor.role is Role.ADMIN

        def admin_tokens():
            require_browser_permission(Permission.SETTINGS)
            return active_tokens()

        async def guarded(action: str, operation) -> bool:
            try:
                await operation()
            except _DENIED:
                ui.notify(f"{action} denied. Verify the administrator password.",
                          color="negative")
                return False
            except ChamberSafetyError as exc:
                ui.notify(f"{action} refused: {exc}", color="negative", multi_line=True)
                return False
            return True

        tiles = ui.column()

        def open_chamber(chamber_id: str) -> None:
            try:
                select(chamber_id)
            except ChamberSafetyError as exc:
                ui.notify(str(exc), color="negative")
                return
            ui.navigate.to("/")

        async def confirm_password(title: str, detail: str) -> str | None:
            with ui.dialog() as dialog, ui.card().classes("min-w-96"):
                ui.label(title).classes("panel-heading")
                ui.label(detail).classes("text-sm")
                field = ui.input("Administrator password", password=True).props(
                    "autocomplete=current-password").classes("w-full")
                with ui.row():
                    ui.button("Confirm", on_click=lambda: dialog.submit(field.value)).props(
                        "unelevated no-caps")
                    ui.button("Cancel", on_click=lambda: dialog.submit(None)).props("flat")
            value = await dialog
            dialog.delete()
            return value or None

        async def remove(chamber_id: str) -> None:
            password = await confirm_password(
                f"Remove chamber {chamber_id}?",
                "The server sends STOP and removes the chamber only after a fresh "
                "verified STOPPED reading. Refused while a profile run is active.")
            if password is None:
                return
            async def op():
                session, csrf = admin_tokens()
                await registry.remove(session, csrf, password, chamber_id)
            if await guarded("Remove", op):
                ui.notify(f"Chamber {chamber_id} removed", color="positive")
                render_tiles.refresh()

        async def retry(chamber_id: str) -> None:
            password = await confirm_password(f"Reconnect chamber {chamber_id}?",
                                              "Validates the entry again and connects.")
            if password is None:
                return
            async def op():
                session, csrf = admin_tokens()
                slot = await registry.retry(session, csrf, password, chamber_id)
                ui.notify("Connected" if slot.online else f"Still offline: {slot.error}",
                          color="positive" if slot.online else "warning", multi_line=True)
            await guarded("Reconnect", op)
            render_tiles.refresh()

        @ui.refreshable
        def render_tiles() -> None:
            current = selected_id()
            with ui.row().classes("w-full gap-3 flex-wrap"):
                for slot in registry.slots():
                    state, temperature, colour = _tile_status(slot)
                    with ui.card().classes("chamber-tile min-w-72").props(
                            f'aria-label="Chamber {slot.chamber_id}"'):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("precision_manufacturing", size="1.6em")
                            ui.label(slot.label).classes("text-h6")
                            if slot.chamber_id == current:
                                ui.badge("selected", color="blue")
                        ui.label(f"ID {slot.chamber_id} · driver {slot.adapter_key}").classes(
                            "text-xs text-grey-7")
                        mode = slot.runtime.mode if slot.online else "—"
                        ui.label(f"Mode: {mode} · source: {slot.source}").classes("text-xs")
                        ui.label(state).classes(f"text-sm {colour}")
                        ui.label(temperature).classes("text-sm")
                        with ui.row().classes("gap-1"):
                            if slot.online:
                                ui.button("Open", icon="dashboard",
                                          on_click=lambda c=slot.chamber_id: open_chamber(c)).props(
                                              "unelevated no-caps dense").mark(
                                                  f"open-{slot.chamber_id}")
                            if is_admin and not slot.online and slot.settings is not None:
                                ui.button("Reconnect", icon="refresh",
                                          on_click=lambda c=slot.chamber_id: retry(c)).props(
                                              "outline no-caps dense")
                            if is_admin and slot.removable:
                                ui.button("Remove", icon="delete",
                                          on_click=lambda c=slot.chamber_id: remove(c)).props(
                                              "flat no-caps dense color=negative").mark(
                                                  f"remove-{slot.chamber_id}")

        with page_frame("/chambers", dashboard_provider(), title="Chambers"):
            ui.label("Chambers controlled by this server").classes("panel-heading")
            ui.label("Each chamber has its own connection, STOP fencing, safety envelope "
                     "and watchdog. STOP on one chamber never affects another. The web STOP "
                     "is not an emergency stop.").classes("demo-banner w-full")
            if registry.catalogue_error:
                ui.label(f"Chamber catalogue problem: {registry.catalogue_error}").classes(
                    "text-negative")
            with tiles:
                render_tiles()
            ui.timer(2.0, render_tiles.refresh)
            if is_admin:
                _render_add_form(registry, admin_tokens, guarded, render_tiles)
            _render_adapters(registry)


def _render_add_form(registry, admin_tokens, guarded, render_tiles) -> None:
    adapters = {spec.key: spec for spec in registry.adapters.available()}
    with ui.column().classes("panel gap-2 w-full"):
        ui.label("Add a chamber").classes("panel-heading")
        ui.label("Takes effect immediately; no server restart. Invalid settings are "
                 "refused and not saved. An unreachable chamber is saved and shown "
                 "offline until it can be reached.").classes("text-xs text-grey-7")
        adapter = ui.select({k: s.label for k, s in adapters.items()}, value="simulator",
                            label="Driver").classes("w-full")
        name = ui.input("Display name").classes("w-full")
        chamber_id = ui.input("Chamber ID (letters, digits, _ or -)").classes("w-full")
        with ui.column().classes("w-full gap-2") as physical:
            address = ui.input("IP address (private IPv4)").classes("w-full")
            serial = ui.input("Expected serial number").classes("w-full")
            with ui.row().classes("w-full gap-3"):
                temp_min = ui.number("Minimum temperature (°C)", value=15.0,
                                     min=HARD_MIN_C, max=HARD_MAX_C)
                temp_max = ui.number("Maximum temperature (°C)", value=35.0,
                                     min=HARD_MIN_C, max=HARD_MAX_C)
            ui.label(f"Envelope within {HARD_MIN_C:g}…{HARD_MAX_C:g} °C, span at most "
                     f"{MAX_ENVELOPE_SPAN_C:g} °C. The chamber's serial number must match."
                     ).classes("text-xs")
            acknowledge = ui.checkbox(
                "Supervised operation: a trained person is present at this chamber")
            lab_mode = ui.checkbox("Isolated lab mode (unattended profile runs)")
            operational = ui.checkbox(
                "Supervised Operational Mode (independent watchdog required)")
            ui.label("The chamber's own limits, over-temperature protection and "
                     "emergency stop remain the primary safety layer.").classes(
                         "text-xs text-orange-9")
        password = ui.input("Current administrator password", password=True).props(
            "autocomplete=current-password").classes("w-full")

        def update_visibility() -> None:
            spec = adapters.get(adapter.value)
            physical.set_visibility(bool(spec and spec.physical))

        adapter.on_value_change(lambda _: update_visibility())
        update_visibility()

        async def add() -> None:
            spec = adapters.get(adapter.value)
            try:
                settings = ChamberSettings(
                    chamber_type=adapter.value,
                    chamber_id=(chamber_id.value or "").strip(),
                    label=(name.value or "").strip(),
                    address=(address.value or "").strip() if spec and spec.physical else "",
                    expected_serial=(serial.value or "").strip() if spec and spec.physical else "",
                    temperature_min_c=float(temp_min.value),
                    temperature_max_c=float(temp_max.value),
                    person_present_acknowledged=bool(acknowledge.value) and bool(spec and spec.physical),
                    lab_mode=bool(lab_mode.value) and bool(spec and spec.physical),
                    operational_mode=bool(operational.value) and bool(spec and spec.physical),
                )
            except (TypeError, ValueError):
                ui.notify("Temperature limits must be numbers.", color="negative")
                return
            secret = password.value

            async def op():
                session, csrf = admin_tokens()
                slot = await registry.add(session, csrf, secret, settings)
                if slot.online:
                    ui.notify(f"Chamber {slot.chamber_id} added and connected",
                              color="positive")
                else:
                    ui.notify(f"Chamber {slot.chamber_id} saved but offline: {slot.error}",
                              color="warning", multi_line=True)
            if await guarded("Add", op):
                password.value = ""
                chamber_id.value = ""
                name.value = ""
            render_tiles.refresh()

        ui.button("Add chamber", icon="add", on_click=add).props("unelevated no-caps")


def _render_adapters(registry) -> None:
    with ui.column().classes("panel gap-1 w-full"):
        ui.label("Installed chamber drivers").classes("panel-heading")
        for spec in registry.adapters.available():
            kind = "hardware" if spec.physical else "simulation"
            ui.label(f"{spec.label} — key {spec.key}, {kind}, {spec.source}").classes("text-sm")
        for missing in registry.adapters.unavailable():
            ui.label(f"Unavailable: {missing.name} ({missing.source}) — {missing.error}").classes(
                "text-sm text-orange-9")
        ui.label("Additional drivers are Python packages installed on the server that "
                 "expose a 'chamber_web.adapters' entry point, enabled by listing their "
                 "names in CHAMBER_ADAPTER_PLUGINS. A driver that fails to load or "
                 "misbehaves affects only the chambers that use it.").classes(
                     "text-xs text-grey-7")
