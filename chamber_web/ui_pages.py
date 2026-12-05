"""G02-B read-only NiceGUI routes. No vendor imports, command calls, or local logs."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timezone
from typing import Callable


from nicegui import ui

from chamber_web.icons import lucide_icon

from chamber_web import __version__
from chamber_web.security.nicegui import active_tokens, require_authenticated_page

from chamber_web.services.web_read_models import (
    EventReader, HistoryReader, RecordPage, RunExporter, UnavailableEventReader,
    UnavailableHistoryReader, UnavailableRunExporter, bounded_search,
)
from chamber_web.ui_state import project_capabilities, project_telemetry, safe_view

# These are public navigation destinations, NOT permissions for control.
NAV_ITEMS = (
    ("dashboard", "Dashboard", "/"),
    ("precision_manufacturing", "Chambers", "/chambers"),
    ("description", "Profiles", "/profiles"),
    ("history", "Run History", "/history"),
    ("list_alt", "Logs", "/logs"),
    ("settings", "Settings", "/settings"),
    ("extension", "Plugins", "/plugins"),
    ("admin_panel_settings", "Admin", "/admin"),
)


@dataclass(frozen=True)
class NavigationContext:
    """G08-min integration point; only a trusted server session resolver may set it."""
    authenticated: bool = False
    role: str | None = None
    permitted_routes: frozenset[str] = frozenset(
        {"/", "/profiles", "/history", "/logs", "/settings"}
    )
    # Set only by the server composition root from its launch-time HIL authorization.
    physical_hil: bool = False
    # The selected chamber is configured but not connected (no simulator stands in).
    chamber_offline: bool = False

    @property
    def mode_label(self) -> str:
        if self.chamber_offline:
            return "chamber offline"
        return "supervised physical HIL" if self.physical_hil else "simulation only"

    @property
    def label(self) -> str:
        if not self.authenticated:
            return "Access: unauthenticated · read-only"
        return f"Role: {self.role or 'unverified'} · {self.mode_label}"


# Only Python composition/bootstrap can set this resolver; no UI handler may modify it.
_navigation_resolver: Callable[[], NavigationContext] | None = None


def install_navigation_resolver(resolver: Callable[[], NavigationContext]) -> None:
    """G08-min integration seam; the resolver must verify the current server session."""
    if not callable(resolver):
        raise TypeError("Navigation resolver must be callable")
    global _navigation_resolver
    _navigation_resolver = resolver


def navigation_context() -> NavigationContext:
    if _navigation_resolver is None:
        return NavigationContext()
    try:
        resolved = _navigation_resolver()
    except Exception:
        return NavigationContext(permitted_routes=frozenset())
    return resolved if isinstance(resolved, NavigationContext) else NavigationContext(
        permitted_routes=frozenset())


def visible_navigation_routes(context: NavigationContext) -> tuple[str, ...]:
    """Cosmetic filter only — server-side G08 guards remain mandatory."""
    return tuple(url for _, _, url in NAV_ITEMS if url in context.permitted_routes)


def render_navigation(active: str, *, context: NavigationContext | None = None) -> None:
    context = context or navigation_context()
    ui.label("Visteon").classes("brand")
    allowed = visible_navigation_routes(context)
    for icon, title, destination in NAV_ITEMS:
        if destination not in allowed:
            continue
        with ui.button(icon=lucide_icon(icon), on_click=lambda url=destination: ui.navigate.to(url)).props(
            f'flat no-caps align=left aria-label="{title}" title="{title}"'
        ).classes("nav-active" if destination == active else ""):
            ui.label(title).classes("nav-text")
    ui.label(f"Climate Chamber {__version__}\n" + (
        "Chamber OFFLINE — no control" if context.chamber_offline
        else "Supervised physical HIL" if context.physical_hil
        else "Server-side simulation only"
    )).classes("side-note whitespace-pre-line").props(
        'aria-label="Chamber offline status"' if context.chamber_offline
        else 'aria-label="Physical chamber status"' if context.physical_hil
        else 'aria-label="Simulated chamber status"')
    ui.label(context.label).classes("side-note access-label")


# Composition-installed top-bar extension (MC-07 chamber selector). Pages
# never import the composition root; it registers this callable instead.
_header_extension: Callable[[], None] | None = None


def install_header_extension(extension: Callable[[], None]) -> None:
    if not callable(extension):
        raise TypeError("Header extension must be callable")
    global _header_extension
    _header_extension = extension


def render_header_extension() -> None:
    if _header_extension is not None:
        try:
            _header_extension()
        except Exception:
            ui.label("Chamber selector unavailable").classes("text-xs text-orange-3")


def render_header(service, *, title: str = "Climate Chamber"):
    with ui.row().classes("topbar"):
        with ui.column().classes("gap-0"):
            ui.label(title).classes("top-title")
            ui.label("Test Control Platform").classes("top-subtitle")
        render_header_extension()
        with ui.column().classes("items-end gap-0"):
            mode_label = ui.label("SIMULATION · ERROR").classes("demo-status")
            identity_label = ui.label("Identity unavailable").classes("text-xs text-grey-4")
            timestamp_label = ui.label("Sample: unavailable").classes("text-xs text-grey-4")

    def update_header() -> None:
        view = project_telemetry(safe_view(service))
        mode_label.set_text(f"● {view.mode} · {view.quality} · {view.operation}")
        identity_label.set_text(view.identity)
        timestamp_label.set_text(f"Sample: {view.sampled_utc}")

    update_header()
    return update_header


@contextmanager
def page_frame(active: str, service, *, title: str):
    with ui.row().classes("app-shell no-wrap"):
        with ui.column().classes("sidebar gap-1"):
            render_navigation(active)
        with ui.column().classes("main-area gap-0"):
            refresh_header = render_header(service, title=title)
            with ui.column().classes("dashboard gap-3"):
                banner = ui.label("Equipment state unverified — read only").classes(
                    "demo-banner w-full")
                yield
    def update_shell():
        if not require_authenticated_page(touch=False):
            return
        refresh_header()
        display = project_telemetry(safe_view(service))
        banner.set_text(f"{display.mode} / READ-ONLY — {display.quality} · "
                        "control commands locked; records come from server services.")
    update_shell()
    ui.timer(2.0, update_shell)


def _status_panel(page, *, empty_text: str):
    if not page.available:
        ui.icon(lucide_icon("cloud_off"), size="2em", color="orange-9").props('aria-hidden="true"')
        ui.label(page.detail or empty_text).classes("text-orange-9")
        ui.label("No run or event records have been fabricated.").classes("text-xs text-grey-7")
    elif not page.records:
        ui.icon(lucide_icon("inbox"), size="2em", color="blue-grey-6").props('aria-hidden="true"')
        ui.label(empty_text).classes("text-grey-7")


def register_pages(
    get_dashboard_service: Callable,
    *, history_reader: HistoryReader | None = None,
    event_reader: EventReader | None = None,
    run_exporter: RunExporter | None = None,
    discovery_provider: Callable | None = None,
) -> None:
    """Composition root may inject G07 readers later, without vendor logic."""
    history = history_reader or UnavailableHistoryReader()
    events = event_reader or UnavailableEventReader()
    exporter = run_exporter or UnavailableRunExporter()

    # /profiles is registered by G03-C with G08 guards in pages/profiles.py.

    @ui.page("/history")
    async def history_page():
        if not require_authenticated_page():
            return
        service = get_dashboard_service()
        with page_frame("/history", service, title="Run History"):
            with ui.column().classes("panel gap-3"):
                ui.label("Run History").classes("panel-heading")
                ui.label("Server-recorded runs only · no data from the live chart cache").classes(
                    "text-xs text-grey-7")
                search = ui.input(label="Search recorded run ID or profile",
                                  placeholder="Search (up to 120 characters)").props(
                                      "outlined dense clearable").classes("w-full max-w-lg")
                status = ui.column().classes("gap-1")
                table = ui.table(columns=[
                    {"name": name, "label": label, "field": name, "align": "left"}
                    for name, label in (
                        ("run_id", "Run ID"), ("profile", "Profile · revision"),
                        ("operator", "Operator"), ("started", "Started (UTC)"),
                        ("ended", "Ended (UTC)"), ("outcome", "Outcome"))
                ], rows=[], row_key="run_id", pagination=15).props("flat bordered").classes(
                    "w-full small-table")

                async def reload():
                    if not require_authenticated_page():
                        return
                    # SQLite reads are synchronous; keep them off the event loop.
                    reader, chamber = history, service.chamber_id
                    try:
                        page = await asyncio.to_thread(
                            reader.list_runs, chamber,
                            search=bounded_search(search.value), limit=50)
                        rows = [{
                            "run_id": row.run_id,
                            "profile": f"{row.profile_name} · r{row.profile_revision}",
                            "operator": row.operator or "—",
                            "started": row.started_at_utc.astimezone(timezone.utc).isoformat(),
                            "ended": (row.ended_at_utc.astimezone(timezone.utc).isoformat()
                                      if row.ended_at_utc else "—"),
                            "outcome": row.outcome,
                        } for row in page.records if row.chamber_id == chamber][:50]
                    except Exception:
                        page = RecordPage(False, detail="Run history service failed; retry later.")
                        rows = []
                    status.clear()
                    with status:
                        _status_panel(page, empty_text="No recorded runs match this search.")
                    table.update_rows(rows)
                ui.button("Search", icon=lucide_icon("search"), on_click=reload).props("outline no-caps")
                ui.separator()
                ui.label("Verified run evidence").classes("text-subtitle2")
                ui.label(
                    "Downloads are checksum-verified, size-bounded and security-audited."
                ).classes("text-xs text-grey-7")
                with ui.row().classes("items-center gap-3 w-full flex-wrap"):
                    export_run_id = ui.input(label="Recorded run ID").props(
                        "outlined dense").classes("min-w-80")
                    export_format = ui.select(
                        {
                            "evidence_zip": "Evidence archive (.zip)",
                            "events_csv": "Events (.csv)",
                            "samples_csv": "Samples (.csv)",
                        }, value="evidence_zip", label="Format",
                    ).props("outlined dense")

                    async def download_evidence():
                        if not require_authenticated_page(touch=False):
                            return
                        session, csrf = active_tokens()
                        try:
                            artifact = await asyncio.to_thread(
                                exporter.export_run, session, csrf,
                                service.chamber_id, export_run_id.value,
                                export_format.value,
                            )
                        except Exception:
                            ui.notify(
                                "Evidence download denied or failed integrity check",
                                color="negative",
                            )
                            return
                        ui.download.content(
                            artifact.content, artifact.filename,
                            media_type=artifact.media_type,
                        )

                    ui.button(
                        "Download verified evidence", icon=lucide_icon("download"),
                        on_click=download_evidence,
                    ).props("outline no-caps")
                await reload()

    @ui.page("/logs")
    async def logs_page():
        if not require_authenticated_page():
            return
        service = get_dashboard_service()
        with page_frame("/logs", service, title="Logs"):
            with ui.column().classes("panel gap-3"):
                ui.label("Persistent Event Logs").classes("panel-heading")
                ui.label("Server-recorded G07 journal events · G08-min audit integration pending").classes(
                    "text-xs text-grey-7")
                with ui.row().classes("items-center gap-3 w-full flex-wrap"):
                    severity = ui.select(["ALL", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
                                         value="ALL", label="Severity").props("outlined dense")
                    search = ui.input(label="Filter recorded messages").props(
                        "outlined dense clearable").classes("min-w-48")
                    ui.button("Apply filters", icon=lucide_icon("filter_list"),
                              on_click=lambda: reload()).props("outline no-caps")
                status = ui.column().classes("gap-1")
                table = ui.table(columns=[
                    {"name": name, "label": label, "field": name, "align": "left"}
                    for name, label in (
                        ("timestamp", "Time (UTC)"), ("severity", "Severity"),
                        ("chamber", "Chamber"), ("operator", "Operator"),
                        ("run", "Run"), ("step", "Step"), ("message", "Message"))
                ], rows=[], row_key="id", pagination=15).props(
                    "flat bordered wrap-cells").classes("w-full small-table")

                async def reload():
                    if not require_authenticated_page():
                        return
                    # SQLite reads are synchronous; keep them off the event loop.
                    reader, chamber = events, service.chamber_id
                    try:
                        page = await asyncio.to_thread(
                            reader.list_events, chamber, severity=severity.value,
                            search=bounded_search(search.value), limit=50)
                        rows = [{
                            "id": row.event_id,
                            "timestamp": row.timestamp_utc.astimezone(timezone.utc).isoformat(),
                            "severity": row.severity,
                            "chamber": row.chamber_id,
                            "operator": row.operator or "—",
                            "run": row.run_id or "—",
                            "step": row.step if row.step is not None else "—",
                            "message": row.message,
                        } for row in page.records if row.chamber_id == chamber][:50]
                    except Exception:
                        page = RecordPage(False, detail="Event log service failed; retry later.")
                        rows = []
                    status.clear()
                    with status:
                        _status_panel(page, empty_text="No recorded events match the filters.")
                    table.update_rows(rows)
                ui.button("Apply filters", icon=lucide_icon("filter_list"),
                          on_click=reload).props("outline no-caps")
                await reload()

    @ui.page("/settings")
    def settings_page():
        if not require_authenticated_page():
            return
        service = get_dashboard_service()
        with page_frame("/settings", service, title="Settings"):
            with ui.column().classes("panel gap-3"):
                ui.label("Server Configuration (read-only)").classes("panel-heading")
                ui.label("Live readback of the running chamber. Administrators change the "
                         "chamber connection below; site approval must still certify "
                         "physical limits.").classes("text-orange-9")
                with ui.column().classes("gap-2") as details:
                    pass

                def update_details():
                    if not require_authenticated_page(touch=False):
                        return
                    view = safe_view(service)
                    cap = project_capabilities(view)
                    display = project_telemetry(view)
                    details.clear()
                    with details:
                        for title, value in (
                            ("Chamber ID", view.chamber_id),
                            ("Backend identity", display.identity),
                            ("Mode", display.mode),
                            ("Reading quality", display.quality),
                            ("Last sample (UTC)", display.sampled_utc),
                            ("Adapter-reported range (not site certified)", cap.temperature_range),
                            ("Start/STOP", cap.start_stop),
                            ("Setpoint readback", cap.setpoint_readback),
                            ("Running readback", cap.running_readback),
                            ("Ramp up", cap.ramp_up), ("Ramp down", cap.ramp_down),
                            ("Control availability", cap.controls_locked_reason),
                        ):
                            with ui.row().classes("settings-row items-start gap-3"):
                                ui.label(title).classes("text-weight-medium settings-key")
                                ui.label(value).classes("settings-value")
                update_details()
                ui.timer(2.0, update_details)
            # Editable chamber connection (Admin only); applies at next server start.
            from chamber_web.pages.chamber_config import render_chamber_config_panel
            render_chamber_config_panel(discovery_provider)
