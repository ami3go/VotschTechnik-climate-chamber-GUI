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

from chamber_web.icons import lucide_icon

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.hil.chamber_settings import ChamberSettings
from chamber_web.hil.physical import HARD_MAX_C, HARD_MIN_C, MAX_ENVELOPE_SPAN_C
from chamber_web.security.auth import AuthenticationError, AuthorizationError, Role
from chamber_web.security.guards import Permission
from chamber_web.services.dashboard import DashboardView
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


class _OfflineTelemetry:
    """Header telemetry for a chamber with no runtime: always unverified."""

    def __init__(self, chamber_id: str):
        self.chamber_id = chamber_id

    def view(self) -> DashboardView:
        return DashboardView(self.chamber_id, error="Chamber offline")


def watch_chamber_runtime(registry, chamber_id: str, *, reload: bool = True) -> None:
    """Act once an open page's chamber has a new runtime.

    Pages bind their services when they load, so without this their controls,
    including STOP, would keep targeting the closed connection. A page that may
    hold unsaved edits passes ``reload=False`` and asks the user instead.
    """
    bound = registry.slot(chamber_id).runtime
    told: list[bool] = []

    def check() -> None:
        try:
            slot = registry.slot(chamber_id)
        except ChamberSafetyError:
            return
        if not slot.online or slot.runtime is bound or told:
            return
        told.append(True)
        if reload:
            ui.navigate.reload()
        else:
            ui.notify("This chamber was reconnected. Save your work and reload the "
                      "page; run controls here use the old connection.",
                      color="warning", multi_line=True, timeout=0, close_button="Close")

    ui.timer(1.0, check)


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
                           select: Callable[[str], None], dashboard_provider: Callable,
                           groups_provider: Callable | None = None,
                           editor_provider: Callable | None = None,
                           discovery_provider: Callable | None = None) -> None:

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

        def open_chamber(chamber_id: str) -> None:
            try:
                select(chamber_id)
            except ChamberSafetyError as exc:
                ui.notify(str(exc), color="negative")
                return
            ui.navigate.to("/")

        dialog_host: list = []  # stable parent, set once the page frame exists

        async def confirm_password(title: str, detail: str) -> str | None:
            # The dialog must NOT be parented to the clicked button: that button lives
            # inside ``render_tiles``, which the 2 s timer rebuilds, and the refresh
            # would delete the dialog while the password is being typed.
            with dialog_host[0], ui.dialog() as dialog, ui.card().classes("min-w-96"):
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

        async def reconnect(chamber_id: str) -> None:
            password = await confirm_password(
                f"Reconnect chamber {chamber_id}?",
                "Checks the settings, tries STOP over any old connection, closes it "
                "and connects again. STOPPED is never assumed without a fresh "
                "verified reading. Refused while a profile run is active.")
            if password is None:
                return
            async def op():
                session, csrf = admin_tokens()
                slot = await registry.reconnect(session, csrf, password, chamber_id)
                if not slot.online:
                    ui.notify(f"Still offline: {slot.error}", color="warning",
                              multi_line=True)
                elif registry.needs_recovery(slot):
                    ui.notify("Connection rebuilt, but STOP is not yet verified. "
                              "Check the chamber, then reconcile STOP under Admin.",
                              color="warning", multi_line=True)
                else:
                    ui.notify("Connected", color="positive")
            await guarded("Reconnect", op)
            render_tiles.refresh()

        @ui.refreshable
        def render_tiles() -> None:
            current = selected_id()
            if not registry.any_online:
                # Refreshed with the tiles: disappears once a Retry succeeds.
                with ui.row().classes("items-center gap-2 no-wrap w-full").mark(
                        "no-chamber-online"):
                    ui.icon(lucide_icon("portable_wifi_off"), color="negative").props('aria-hidden="true"').classes("text-2xl")
                    ui.label("NO CHAMBER ONLINE — control is unavailable. "
                             + ("Fix the chamber catalogue file, then restart the server."
                                if registry.catalogue_error else
                                "An administrator can Reconnect or fix a chamber below.")
                             ).classes("text-negative font-bold")
            with ui.row().classes("w-full gap-3 flex-wrap"):
                for slot in registry.slots():
                    state, temperature, colour = _tile_status(slot)
                    with ui.card().classes("chamber-tile min-w-72").props(
                            f'aria-label="Chamber {slot.chamber_id}"'):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon(lucide_icon("precision_manufacturing"), size="1.6em").props('aria-hidden="true"')
                            ui.label(slot.label).classes("text-h6")
                            if slot.chamber_id == current:
                                ui.badge("selected", color="blue")
                        ui.label(f"ID {slot.chamber_id} · driver {slot.adapter_key}").classes(
                            "text-xs text-grey-7")
                        mode = slot.runtime.mode if slot.online else "—"
                        ui.label(f"Mode: {mode} · source: {slot.source}").classes("text-xs")
                        ui.label(state).classes(f"text-sm {colour}")
                        ui.label(temperature).classes("text-sm")
                        health_reason = registry.needs_recovery(slot)
                        if health_reason:
                            ui.label(health_reason).classes("text-xs text-orange-9")
                        with ui.row().classes("gap-1"):
                            if slot.online:
                                ui.button("Open", icon=lucide_icon("dashboard"),
                                          on_click=lambda c=slot.chamber_id: open_chamber(c)).props(
                                              "unelevated no-caps dense").mark(
                                                  f"open-{slot.chamber_id}")
                            if is_admin and (health_reason or slot.recoverable):
                                ui.button("Reconnect", icon=lucide_icon("refresh"),
                                          on_click=lambda c=slot.chamber_id: reconnect(c)).props(
                                              "outline no-caps dense").mark(
                                                  f"reconnect-{slot.chamber_id}")
                            if is_admin and slot.removable:
                                ui.button("Remove", icon=lucide_icon("delete"),
                                          on_click=lambda c=slot.chamber_id: remove(c)).props(
                                              "flat no-caps dense color=negative").mark(
                                                  f"remove-{slot.chamber_id}")

        try:
            service = dashboard_provider()
        except ChamberSafetyError:
            # No chamber is online. This page must still open so one can be recovered.
            service = _OfflineTelemetry(selected_id())
        with page_frame("/chambers", service, title="Chambers"):
            ui.label("Chambers controlled by this server").classes("panel-heading")
            ui.label("Each chamber has its own connection, STOP fencing, safety envelope "
                     "and watchdog. STOP on one chamber never affects another. The web STOP "
                     "is not an emergency stop.").classes("demo-banner w-full")
            if registry.catalogue_error:
                ui.label(f"Chamber catalogue problem: {registry.catalogue_error}").classes(
                    "text-negative")
            dialog_host.append(ui.element("div"))
            render_tiles()
            ui.timer(2.0, render_tiles.refresh)
            if is_admin:
                _render_add_form(registry, admin_tokens, guarded, render_tiles,
                                 discovery_provider)
            if groups_provider is not None and editor_provider is not None:
                _render_group_runs(registry, groups_provider(), editor_provider,
                                   selected_id, actor, guarded)
            _render_adapters(registry, is_admin=is_admin)


def _render_add_form(registry, admin_tokens, guarded, render_tiles,
                     discover_chambers: Callable | None = None) -> None:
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
            verify = _render_discovery(discover_chambers, lambda d: fill_discovered(d),
                                       lambda: address)
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                address = ui.input("IP address (private IPv4)").classes("flex-grow min-w-64")
                verify_button = ui.button("Verify this IP", icon=lucide_icon("wifi_find")).props(
                    "outline no-caps")
            serial = ui.input("Expected serial number").classes("w-full")
            ui.label("Operators get full control: manual setpoints and profile runs, "
                     "within the approved temperature envelope. No independent software "
                     "watchdog is used. The chamber's own limits, over-temperature "
                     "protection and emergency stop remain the primary safety layer."
                     ).classes("text-xs text-orange-9")
        with ui.column().classes("w-full gap-2") as simulator:
            simulator_host = ui.input("Docker simulator host", value="127.0.0.1").classes("w-full")
            simulator_port = ui.number("S!MPAC TCP port", value=2049, min=1,
                                       max=65535, precision=0).classes("w-full")
            ui.label(
                "Explicit software-simulator mode. The Python driver must report a "
                "SIMULATED model and SIM-* serial. A physical chamber identity is refused; "
                "there is no physical or in-memory fallback."
            ).classes("text-xs text-positive")
        with ui.column().classes("w-full gap-2") as limits:
            with ui.row().classes("w-full gap-3"):
                temp_min = ui.number("Minimum temperature (°C)", value=15.0,
                                     min=HARD_MIN_C, max=HARD_MAX_C)
                temp_max = ui.number("Maximum temperature (°C)", value=35.0,
                                     min=HARD_MIN_C, max=HARD_MAX_C)
            ui.label(f"Driver setpoint envelope within {HARD_MIN_C:g}…{HARD_MAX_C:g} °C, "
                     f"span at most {MAX_ENVELOPE_SPAN_C:g} °C."
                     ).classes("text-xs")
        password = ui.input("Current administrator password", password=True).props(
            "autocomplete=current-password").classes("w-full")

        def fill_discovered(device) -> None:
            # The discovering driver, not a hard-coded manufacturer.
            adapter.value = getattr(device, "adapter_key", None) or adapter.value
            update_visibility()
            address.value = device.address
            serial.value = device.serial_number
            # Chamber ID and envelope are deliberately NOT
            # manufactured from network-discovered data.
            ui.notify("Address and serial filled. Review safety limits, "
                      "then add with the administrator password.",
                      color="info", multi_line=True)

        verify_button.on_click(verify)

        def update_visibility() -> None:
            spec = adapters.get(adapter.value)
            physical.set_visibility(bool(spec and spec.physical))
            is_votsch_simulator = adapter.value == "votsch-simulator"
            simulator.set_visibility(is_votsch_simulator)
            limits.set_visibility(bool(spec and (spec.physical or is_votsch_simulator)))

        adapter.on_value_change(lambda _: update_visibility())
        update_visibility()

        async def add() -> None:
            spec = adapters.get(adapter.value)
            try:
                if adapter.value == "votsch-simulator":
                    port_value = simulator_port.value
                    if port_value is None or not float(port_value).is_integer():
                        raise ValueError("S!MPAC port must be a whole number")
                settings = ChamberSettings(
                    chamber_type=adapter.value,
                    chamber_id=(chamber_id.value or "").strip(),
                    label=(name.value or "").strip(),
                    address=((address.value or "").strip() if spec and spec.physical
                             else (simulator_host.value or "").strip()
                             if adapter.value == "votsch-simulator" else ""),
                    simulator_port=(int(simulator_port.value)
                                    if adapter.value == "votsch-simulator" else 2049),
                    expected_serial=(serial.value or "").strip() if spec and spec.physical else "",
                    temperature_min_c=float(temp_min.value),
                    temperature_max_c=float(temp_max.value),
                    # Physical chambers always get normal full control (manual +
                    # profile runs) via the isolated-lab admission path.
                    lab_mode=bool(spec and spec.physical),
                )
            except (TypeError, ValueError):
                ui.notify("Connection settings and temperature limits must be valid numbers.",
                          color="negative")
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
                if spec and spec.physical:
                    # Credential hygiene is advice; it never blocks adding a chamber.
                    from chamber_web.security.nicegui import (
                        factory_credential_warning, get_security)
                    warning = factory_credential_warning(
                        *get_security().factory_credentials_active())
                    if warning:
                        ui.notify(warning, color="warning", multi_line=True)
            render_tiles.refresh()

        ui.button("Add chamber", icon=lucide_icon("add"), on_click=add).props("unelevated no-caps")


def _render_adapters(registry, *, is_admin: bool = False) -> None:
    """Short driver summary; details live on the admin Plugins page."""
    with ui.column().classes("panel gap-1 w-full"):
        ui.label("Installed chamber drivers").classes("panel-heading")
        for spec in registry.adapters.available():
            kind = "hardware" if spec.physical else "simulation"
            version = f" {spec.version}" if spec.version else ""
            ui.label(f"{spec.label} — key {spec.key}, {kind}, {spec.source}{version}").classes(
                "text-sm")
        for missing in registry.adapters.unavailable():
            ui.label(f"Unavailable: {missing.name} ({missing.source}) — {missing.error}").classes(
                "text-sm text-orange-9")
        if is_admin:
            ui.button("Manage plugins", icon=lucide_icon("extension"),
                      on_click=lambda: ui.navigate.to("/plugins")).props(
                          "outline no-caps dense")

def _render_discovery(discover_chambers, on_select, address_getter):
    """Read-only Vötsch/Weiss network auto-detect (moved from the Settings page).

    Returns the "verify this IP" coroutine for the address field's button.
    """
    import asyncio
    import logging
    from chamber_web.security.nicegui import get_security
    log = logging.getLogger(__name__)
    state = {"scanning": False}

    with ui.column().classes("w-full gap-2"):
        ui.label("Auto-detect Vötsch / Weiss chambers").classes("text-subtitle2")
        ui.label("Scans from this server, not the browser: the server's private local /24 "
                 "subnets, or one private chamber IP or a /24-or-narrower subnet. Read-only "
                 "GET CHAMBER INFO only; no control commands.").classes("text-xs text-grey-7")
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            subnet = ui.input(
                "Chamber IP or private subnet (e.g. 192.168.1.10 or 192.168.1.0/24)"
            ).props("outlined dense").classes("min-w-64 flex-grow")
            scan_button = ui.button("Auto-detect chambers", icon=lucide_icon("travel_explore")).props(
                "outline no-caps")
            local_button = ui.button("Scan local networks", icon=lucide_icon("lan")).props(
                "outline no-caps")
        status = ui.label("Discovery is manual and read-only.").classes("text-xs text-grey-7")
        results = ui.column().classes("w-full gap-2")

    async def scan(*, local_only=False, ip_only=False) -> None:
        if state["scanning"]:
            return
        try:
            actor = require_browser_permission(Permission.SETTINGS)
        except _DENIED:
            ui.notify("Administrator session expired or access denied", color="negative")
            return
        if local_only:
            scope = None
        elif ip_only:
            scope = (address_getter().value or "").strip() or None
        else:
            scope = ((subnet.value or "").strip() or (address_getter().value or "").strip()
                     or None)
        if ip_only and not scope:
            status.set_text("Enter a private IPv4 address before verification.")
            ui.notify("Enter the chamber IP address first", color="negative")
            return
        state["scanning"] = True
        scan_button.disable()
        results.clear()
        status.set_text(f"Checking {scope} on TCP 2049 using read-only identity queries…"
                        if scope else "Scanning server-side private IPv4 networks using "
                        "read-only GET CHAMBER INFO queries (12s watchdog)…")
        try:
            if discover_chambers is None:
                raise RuntimeError("Discovery service unavailable in this server")
            devices = await asyncio.wait_for(asyncio.to_thread(discover_chambers, scope),
                                             timeout=15.0)
            require_browser_permission(Permission.SETTINGS)
            get_security().audit(actor, "chamber.discovery", "SUCCESS",
                                 detail=f"Found {len(devices)} chambers")
        except _DENIED:
            results.clear()
            status.set_text("Administrator authorization expired; results discarded.")
            return
        except (ValueError, RuntimeError, asyncio.TimeoutError) as exc:
            reason = ("Discovery watchdog expired. Check the server-side network or try one IP."
                      if isinstance(exc, asyncio.TimeoutError)
                      else str(exc) or "Discovery rejected the request.")
            status.set_text(f"Discovery failed: {reason}")
            ui.notify(reason, color="negative", multi_line=True)
            return
        except Exception:
            log.exception("Unexpected read-only chamber discovery failure")
            status.set_text("Discovery failed due to an internal error. Review the server "
                            "logs and confirm the pinned external driver was installed.")
            ui.notify("Discovery internal error; check server logs", color="negative")
            return
        finally:
            state["scanning"] = False
            scan_button.enable()
        status.set_text(
            f"Found {len(devices)} compatible chamber(s). Discovery does not certify "
            "hardware safety or connect a controller." if devices else
            "No compatible Vötsch/Weiss chambers responded on TCP 2049. Check the server "
            "subnet, network connection and chamber IP settings.")
        with results:
            for device in devices:
                with ui.row().classes("items-center w-full gap-3 flex-wrap"):
                    ui.label(f"{device.address} · {device.model} · S/N "
                             f"{device.serial_number}").classes("flex-grow")
                    ui.button("Select", icon=lucide_icon("add"),
                              on_click=lambda d=device: select(d)).props("outline no-caps")

    def select(device) -> None:
        try:
            require_browser_permission(Permission.SETTINGS)
        except _DENIED:
            ui.notify("Administrator session expired or access denied", color="negative")
            return
        on_select(device)

    async def scan_selected():
        await scan()

    async def scan_local():
        await scan(local_only=True)

    async def verify_ip():
        await scan(ip_only=True)

    scan_button.on_click(scan_selected)
    local_button.on_click(scan_local)
    return verify_ip


def _render_group_runs(registry, groups, editor_provider, selected_id, actor, guarded) -> None:
    """MC-08: one profile revision on several chambers, now or at a set time."""
    import time
    from chamber_web.security.nicegui import active_tokens

    may_run = actor is not None and actor.role in (Role.ADMIN, Role.OPERATOR)
    with ui.column().classes("panel gap-2 w-full"):
        ui.label("Run a profile on several chambers").classes("panel-heading")
        ui.label("Every chamber is checked first and must be ready; if any chamber fails "
                 "to start, the others started by this group are stopped. After the start "
                 "each chamber runs and stops independently — a fault on one never stops "
                 "another. Schedules use your own sign-in, cannot exceed its lifetime and "
                 "are cancelled if the server restarts.").classes("text-xs text-grey-7")
        if may_run:
            online = {s.chamber_id: f"{s.label} ({s.chamber_id})"
                      for s in registry.slots() if s.online}
            source = ui.select(online, value=selected_id() if selected_id() in online
                               else next(iter(online), None),
                               label="Profile from chamber").classes("w-full")
            profile = ui.select({}, label="Saved profile (current revision)").classes("w-full")
            targets = ui.select(online, multiple=True, value=[],
                                label="Run on chambers").props("use-chips").classes("w-full")
            delay = ui.number("Start in minutes (blank = now)", min=0, max=1440).classes("w-64")
            secret = ui.input("Your password (required to schedule)", password=True).props(
                "autocomplete=current-password").classes("w-full")

            def load_profiles() -> None:
                options = {}
                try:
                    for header in editor_provider(source.value).profiles(limit=100):
                        options[f"{header.profile_id}|{header.current_revision}"] = (
                            f"{header.name} · r{header.current_revision}")
                except Exception as exc:
                    ui.notify(f"Profiles unavailable: {exc}", color="negative")
                profile.options = options
                profile.value = next(iter(options), None)
                profile.update()
                if source.value and source.value not in (targets.value or []):
                    targets.value = [*(targets.value or []), source.value]

            source.on_value_change(lambda _: load_profiles())
            load_profiles()

            async def submit() -> None:
                if not require_authenticated_page(touch=False):
                    return
                if not profile.value:
                    ui.notify("Choose a saved profile", color="warning")
                    return
                profile_id, revision = profile.value.split("|")
                session, csrf = active_tokens()
                minutes = delay.value

                async def op():
                    if minutes:
                        await groups.schedule_group(
                            session, csrf, secret.value or "", source.value, profile_id,
                            int(revision), list(targets.value or []),
                            time.time() + float(minutes) * 60)
                        ui.notify("Group scheduled", color="positive")
                    else:
                        await groups.start_group(session, csrf, source.value, profile_id,
                                                 int(revision), list(targets.value or []))
                        ui.notify("Group started on all chambers", color="positive")
                if await guarded("Group run", op):
                    secret.value = ""
                render_groups.refresh()

            ui.button("Start / schedule group", icon=lucide_icon("play_arrow"), on_click=submit).props(
                "unelevated no-caps")

        async def stop(group_id: str) -> None:
            session, csrf = active_tokens()

            async def op():
                errors = await groups.stop_group(session, csrf, group_id)
                ui.notify("STOP sent to each chamber" if not errors else
                          "Some chambers did not accept STOP: " + "; ".join(errors),
                          color="warning" if errors else "positive", multi_line=True)
            await guarded("Stop group", op)
            render_groups.refresh()

        async def cancel(group_id: str) -> None:
            session, csrf = active_tokens()

            async def op():
                groups.cancel_schedule(session, csrf, group_id)
                ui.notify("Schedule cancelled", color="positive")
            await guarded("Cancel schedule", op)
            render_groups.refresh()

        @ui.refreshable
        def render_groups() -> None:
            for group in groups.groups()[:20]:
                states = groups.member_states(group)
                with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                    when = f" · at {group.scheduled_for_utc} UTC" if group.scheduled_for_utc else ""
                    ui.label(f"{group.status} · {group.profile_name} r{group.source_revision}"
                             f" · by {group.created_by}{when}").classes("font-bold")
                    ui.label(", ".join(f"{cid}: {state}" for cid, state in states.items())
                             ).classes("text-sm")
                    if group.error:
                        ui.label(group.error).classes("text-sm text-negative")
                    if may_run and group.status == "RUNNING":
                        ui.button("Stop group", icon=lucide_icon("stop"),
                                  on_click=lambda g=group.group_id: stop(g)).props(
                                      "unelevated no-caps dense color=negative").mark(
                                          f"stop-group-{group.group_id}")
                    if may_run and group.status == "SCHEDULED":
                        ui.button("Cancel schedule", icon=lucide_icon("cancel"),
                                  on_click=lambda g=group.group_id: cancel(g)).props(
                                      "outline no-caps dense")
        render_groups()
        ui.timer(2.0, render_groups.refresh)
