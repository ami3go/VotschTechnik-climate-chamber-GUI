"""Settings-tab chamber summary (read only).

Chambers are added, removed and reconnected on the Chambers page without a
server restart (MC-04/MC-07); network auto-detect moved there too. This panel
only reports what the selected chamber is running and where its configuration
came from. The legacy single-chamber ``chamber_settings.json`` is no longer
edited here; an existing file is migrated into the chamber catalogue.
"""
from __future__ import annotations

from typing import Callable

from nicegui import ui

from chamber_web.icons import lucide_icon

from chamber_web.security.auth import Role
from chamber_web.security.nicegui import current_actor, factory_credential_warning, get_security


def render_chamber_config_panel(discover_chambers: Callable | None = None) -> None:
    """Read-only connection summary for the selected chamber."""
    from chamber_web.main import (
        active_chamber_authorization, chamber_online, get_dashboard_service,
        profile_execution_lab,
    )

    actor = current_actor()
    online = chamber_online()
    hil, source = active_chamber_authorization() if online else (None, "")
    lab = profile_execution_lab() if online else None
    with ui.column().classes("panel gap-2"):
        ui.label("Chamber Connection").classes("panel-heading")
        if not online:
            ui.label(get_dashboard_service().view().error or "OFFLINE").classes(
                "font-bold text-negative")
        elif hil is None:
            ui.label("Running: Simulator (no hardware)").classes("font-bold")
        elif lab is not None:
            ui.label(
                f"Running: PHYSICAL · "
                f"{'operational mode (watchdog)' if lab.independent_watchdog else 'isolated lab mode'}"
                f" · {hil.chamber_id} · {hil.address} · serial {hil.expected_serial} · "
                f"{hil.temperature_min_c:g}…{hil.temperature_max_c:g} °C").classes(
                    "font-bold text-negative")
        else:
            ui.label(
                f"Running: SUPERVISED PHYSICAL HIL · {hil.chamber_id} · {hil.address} · "
                f"serial {hil.expected_serial} · "
                f"{hil.temperature_min_c:g}…{hil.temperature_max_c:g} °C").classes(
                    "font-bold text-negative")
        if online:
            ui.label(f"Configuration source: {source}").classes("text-xs text-grey-8")
        if source == "environment":
            ui.label("CHAMBER_HIL_* environment variables configure this chamber; it "
                     "cannot be changed from the browser.").classes("text-xs text-orange-9")
        ui.label(
            "Chambers are added, removed and reconnected on the Chambers page — "
            "changes apply immediately, without a server restart. Network "
            "auto-detect is in the Chambers page's Add form."
        ).classes("text-sm text-blue-9")
        ui.button("Open Chambers page", icon=lucide_icon("precision_manufacturing"),
                  on_click=lambda: ui.navigate.to("/chambers")).props("outline no-caps")
        if actor is not None and actor.role is Role.ADMIN:
            warning = factory_credential_warning(*get_security().factory_credentials_active())
            if warning:
                ui.label("Security advisory: " + warning).classes("text-sm text-orange-9")
        ui.label("The software envelope is a secondary guard: the chamber's own limits "
                 "and emergency stop remain the primary safety layer.").classes(
                     "text-xs text-grey-7")
