"""NiceGUI read-only Dashboard bound to the server-owned generic service.

G05 exposes server-authorized manual control of one FakeBackend by default, or
of ONE supervised physical Vötsch chamber when the server is launched with a
complete CHAMBER_HIL_* authorization (loopback deployment only).
G03-C stores immutable profiles in /profiles; Dashboard runs saved revisions through G06/G08.
"""
from __future__ import annotations

import asyncio
import os

from datetime import datetime, timedelta
from pathlib import Path

from .security.paths import configure_nicegui_storage

configure_nicegui_storage()

from nicegui import app, ui  # noqa: E402

from .icons import lucide_icon, register_lucide_assets

register_lucide_assets(app)

from .domain.chamber import ChamberSafetyError
from .hil.lab_mode import LabMode
from .hil.supervised_profile import SupervisedProfileRuntime
from .pages.chambers import (
    register_chambers_page, render_chamber_selector, watch_chamber_runtime,
)
from .libraries.registry import default_library_registry
from .pages.plugins import register_plugins_page
from .composition.chamber_registry import ChamberRegistry
from .composition.chamber_runtime import ChamberRuntime
from .composition.group_runs import GroupRunService
from .security.nicegui import (active_tokens, cookie_secret, current_actor, deployment_policy,
                               get_security, logout, require_authenticated_page)
from .security.auth import AuthenticationError, AuthorizationError, Role, SecurityProfile
from .services.dashboard import DashboardView
from .services.run_readers import RunExportService, RunStoreReader
from .ui_pages import (NavigationContext, install_header_extension,
                       install_navigation_resolver, register_pages,
                       render_header_extension, render_navigation)
from .ui_state import (project_capabilities, project_chamber_identity,
                       project_telemetry, safe_view)

from .model import MAX_TEMP, MIN_TEMP


# MC-03/MC-04: every chamber is a ChamberRuntime held by one server-owned
# registry, independent of any client/browser lifecycle. Physical I/O only via
# a complete, validated per-chamber authorization: the CHAMBER_HIL_* process
# environment (pinned) or an administrator-added catalogue entry. A broken or
# unreachable catalogue chamber is shown offline and never stops the server.
_security = get_security()


def _watchdog_root() -> Path:
    from .services.profile_runtime import run_journal_directory
    return run_journal_directory() / "watchdog"


_REGISTRY = ChamberRegistry(
    security=_security, deployment_policy=deployment_policy, process_env=os.environ,
    security_provider=get_security,
    runtime_options={"simulated_slew_c_per_s": 0.25,
                     "watchdog_root_provider": _watchdog_root},
)
_SOURCE_LABELS = {"environment": "environment", "catalogue": "chamber settings",
                  "default": "default"}


def chamber_registry() -> ChamberRegistry:
    return _REGISTRY


def default_chamber_id() -> str:
    return _REGISTRY.default_id()


def selected_chamber_id() -> str:
    """The signed-in user's chosen chamber (server-side storage), else the default."""
    try:
        chosen = app.storage.user.get("chamber_id")
    except Exception:  # outside a page/request context
        chosen = None
    if isinstance(chosen, str) and _REGISTRY.has(chosen):
        return chosen
    return _REGISTRY.default_id()


def resolve_chamber_id(chamber_id: str | None = None) -> str:
    return chamber_id if chamber_id is not None else selected_chamber_id()


def select_chamber(chamber_id: str) -> None:
    """Persist the user's chamber choice; only configured, online ids are accepted."""
    if not _REGISTRY.has(chamber_id):
        raise ChamberSafetyError(f"Chamber {chamber_id!r} is not available")
    app.storage.user["chamber_id"] = chamber_id


def chamber_runtime(chamber_id: str | None = None) -> ChamberRuntime:
    return _REGISTRY.get(resolve_chamber_id(chamber_id))


def chamber_online(chamber_id: str | None = None) -> bool:
    """True when the (selected) chamber is connected and may be used by pages."""
    return _REGISTRY.has(resolve_chamber_id(chamber_id))


class OfflineChamberService:
    """Read-only page-frame stand-in for an offline chamber: no I/O, no control.

    A configured chamber that is not connected is shown OFFLINE with its
    reason; it is never replaced by a simulator.
    """

    def __init__(self, chamber_id: str):
        self.chamber_id = chamber_id

    def view(self) -> DashboardView:
        if self.chamber_id:
            try:
                reason = _REGISTRY.slot(self.chamber_id).error or "not connected"
            except ChamberSafetyError as exc:
                reason = str(exc)
            message = f"OFFLINE — chamber {self.chamber_id!r}: {reason}"
        else:
            message = "OFFLINE — " + (_REGISTRY.offline_summary() or "no chamber configured")
        return DashboardView(chamber_id=self.chamber_id, error=message, offline=True)


# Back-compatible names bound to the DEFAULT chamber (scripts and tests).
# None when no chamber is online at start (never a substitute simulator).
_default_runtime = _REGISTRY.get(_REGISTRY.default_id()) if _REGISTRY.any_online else None
_dashboard_service = _default_runtime.dashboard if _default_runtime else None
_manual_service = _default_runtime.manual if _default_runtime else None
_HIL = _default_runtime.hil if _default_runtime else None
_LAB = _default_runtime.lab if _default_runtime else None
_MODE = _default_runtime.mode if _default_runtime else "offline"
_HIL_SOURCE = (_SOURCE_LABELS.get(_default_runtime.source, _default_runtime.source)
               if _default_runtime else "")


def profile_execution_is_simulation(chamber_id: str | None = None) -> bool:
    """Trusted composition flag; browser input cannot enable profile execution."""
    return chamber_runtime(chamber_id).hil is None


def profile_execution_supervision(chamber_id: str | None = None) -> SupervisedProfileRuntime | None:
    """Trusted composition context for H02 supervised physical runs."""
    return chamber_runtime(chamber_id).supervised


def profile_execution_lab(chamber_id: str | None = None) -> LabMode | None:
    """Trusted isolated-lab context for unattended physical profile runs."""
    return chamber_runtime(chamber_id).lab


def get_supervision_host(chamber_id: str | None = None):
    return chamber_runtime(chamber_id).supervision


def attach_profile_execution(chamber_id: str, service) -> None:
    chamber_runtime(chamber_id).attach_execution(service)


async def _startup_profile_recording() -> None:
    # Reconcile the G07 run journal before any profile run is accepted; a
    # failed journal stays fail-closed and refuses starts before mutation.
    from .pages.profiles import get_profile_runtime
    get_profile_runtime()


async def _shutdown_profile_runs() -> None:
    from .pages.profiles import shutdown_profile_execution
    await shutdown_profile_execution()


def _execution_for(chamber_id: str):
    from .pages.profiles import get_profile_execution_service
    return get_profile_execution_service(chamber_id)


# MC-08: one profile on several chambers, now or scheduled.
_GROUPS = GroupRunService(registry=_REGISTRY, security_provider=get_security,
                          execution_provider=_execution_for)


def group_runs() -> GroupRunService:
    return _GROUPS


app.on_startup(_startup_profile_recording)
app.on_startup(_REGISTRY.start_all)
# Each chamber STOPs its running profile before its watchdog and backend close;
# chambers close in reverse order.
app.on_shutdown(_GROUPS.shutdown)  # pending schedules never fire after shutdown
app.on_shutdown(_shutdown_profile_runs)
app.on_shutdown(_REGISTRY.close_all)


def get_profile_manual_guard(chamber_id: str | None = None):
    """Composition-owned G05 guard for safe operator-to-profile lease handoff."""
    return chamber_runtime(chamber_id).manual_guard


def get_dashboard_service(chamber_id: str | None = None):
    """The chamber's dashboard; a read-only OFFLINE stand-in when it is offline."""
    cid = resolve_chamber_id(chamber_id)
    if not _REGISTRY.has(cid):
        return OfflineChamberService(cid)
    return _REGISTRY.get(cid).dashboard


def get_manual_service(chamber_id: str | None = None):
    return chamber_runtime(chamber_id).manual


def active_chamber_authorization(chamber_id: str | None = None):
    """A chamber's validated HIL authorization and where it came from."""
    runtime = chamber_runtime(chamber_id)
    return runtime.hil, _SOURCE_LABELS.get(runtime.source, runtime.source)


def _selected_is_physical() -> bool:
    try:
        return chamber_runtime().hil is not None
    except ChamberSafetyError:
        return False


# Role-driven navigation is presentation only; all service mutations are guarded.
def _server_navigation_context() -> NavigationContext:
    actor = current_actor()
    routes = {"/", "/chambers", "/profiles", "/history", "/logs", "/settings"}
    # Lease administration remains available to both roles that are already
    # authorized to control a chamber. Viewers do not see or enter this page.
    if actor is not None and actor.role in (Role.ADMIN, Role.OPERATOR):
        routes.add("/admin")
    if actor is not None and actor.role is Role.ADMIN:
        routes.add("/plugins")
    return NavigationContext(
        authenticated=actor is not None,
        role=actor.role.value if actor else None,
        permitted_routes=frozenset(routes) if actor else frozenset(),
        physical_hil=_selected_is_physical(),
        chamber_offline=not chamber_online(),
    )


install_navigation_resolver(_server_navigation_context)

def _run_journal_store():
    """Composition-owned G07 journal for read-only history/log projection.

    Resolved lazily so an unavailable journal (fail-closed start) yields an
    unavailable page rather than a second, uncoordinated store handle.
    """
    from .pages.profiles import get_profile_runtime
    return get_profile_runtime().store


# G07-C read-only readers project the one owned run journal into /history and
# /logs; authorization stays at the page boundary and reads are offloaded off
# the event loop. No reader is fabricated when the journal is unavailable.
register_pages(
    get_dashboard_service,
    history_reader=RunStoreReader(_run_journal_store),
    event_reader=RunStoreReader(_run_journal_store),
    run_exporter=RunExportService(_run_journal_store, get_security),
    discovery_provider=lambda network: chamber_registry().adapters.discover(network),
)
def _editor_for(chamber_id: str):
    from .pages.profiles import get_profile_editor_service
    return get_profile_editor_service(chamber_id)


register_chambers_page(registry_provider=chamber_registry, selected_id=selected_chamber_id,
                       select=select_chamber, dashboard_provider=get_dashboard_service,
                       groups_provider=group_runs, editor_provider=_editor_for,
                       discovery_provider=lambda network: chamber_registry().adapters.discover(network))
register_plugins_page(registry_provider=chamber_registry,
                      dashboard_provider=get_dashboard_service,
                      library_provider=default_library_registry)
install_header_extension(
    lambda: render_chamber_selector(chamber_registry, selected_chamber_id, select_chamber))


CSS = (Path(__file__).parent / "assets" / "style.css").read_text(encoding="utf-8")
ui.add_css(CSS, shared=True)


def _columns(columns: list[tuple[str, str]]) -> list[dict]:
    return [{"name": field, "label": title, "field": field, "align": "left"}
            for field, title in columns]


def _panel_title(icon: str, title: str) -> None:
    with ui.row().classes("items-center gap-2"):
        ui.icon(lucide_icon(icon), color="blue-grey-10").props('aria-hidden="true"').classes("text-2xl")
        ui.label(title).classes("panel-heading")


@ui.page("/")
def dashboard() -> None:
    if not require_authenticated_page():
        return
    if not chamber_online():
        # No silent simulator: the Chambers page shows why it is offline.
        ui.navigate.to("/chambers")
        return
    try:
        service = get_dashboard_service()
    except ChamberSafetyError:
        ui.navigate.to("/chambers")  # nothing online: recover a chamber there
        return
    # Bind this page to ONE chamber for its whole lifetime: handlers
    # never follow a later selection change in another tab.
    _rt = chamber_runtime(service.chamber_id)
    watch_chamber_runtime(_REGISTRY, service.chamber_id)

    def scroll_to(section: str) -> None:
        # Section names are fixed in this module, never user-controlled.
        ui.run_javascript(
            f"document.getElementById({section!r})?.scrollIntoView("
            "{behavior:'smooth',block:'start'})"
        )

    async def execute_manual(action: str) -> None:
        """Page event handler: pass only server-side G08 session tokens to G05."""
        if not require_authenticated_page(touch=False):
            return
        session, csrf = active_tokens()
        if action == "set_temperature":
            kw = {"target_c": target_input.value}
        else:
            kw = {}
        outcome_label.set_text(
            "STOP_REQUESTED — attempting STOP and checking readback"
            if action == "stop" else f"PENDING — {action}")
        try:
            result = await asyncio.to_thread(
                _rt.manual.command, session, csrf, service.chamber_id,
                action, **kw)
        except Exception as exc:
            # Mutation-time G08 checks deny forged/revoked sessions. Other
            # unexpected service failures must NOT be classified as verified
            # rejections or successful physical/device outcomes.
            from .security.auth import AuthenticationError, AuthorizationError
            denied = isinstance(exc, (AuthenticationError, AuthorizationError))
            state = "REJECTED" if denied else "UNKNOWN"
            outcome_label.set_text(
                f"{state} — {'permission denied' if denied else 'server result unverified'} "
                f"({type(exc).__name__})")
            ui.notify(
                "Control denied" if denied else "Control effect unverified",
                color="negative")
            return
        outcome_label.set_text(
            f"{result.state.value} · {result.action} · {result.message}")
        if result.state.value != "CONFIRMED":
            ui.notify(result.message, color="warning")
        refresh_manual()

    shown_presets: list[tuple[float, ...] | None] = [None]

    def use_suggestion(value: float) -> None:
        # Cosmetic text-field helper: never dispatch a preset automatically.
        target_input.value = value

    def render_presets(values: tuple[float, ...]) -> None:
        if values == shown_presets[0]:
            return
        shown_presets[0] = values
        preset_row.clear()
        with preset_row:
            if values:
                ui.label("Suggestions:").classes("preset-caption")
            for value in values:
                ui.button(f"{value:g} °C", on_click=lambda v=value: use_suggestion(v)).props(
                    "outline dense no-caps size=sm").classes("preset-chip").tooltip(
                        "Fills the target field only — press Set Target to send")

    def refresh_manual() -> None:
        if not require_authenticated_page(touch=False):
            return
        try:
            data = _rt.manual.view(active_tokens()[0], service.chamber_id)
        except Exception:
            outcome_label.set_text("UNKNOWN — manual status unavailable")
            for b in (start_button, set_button):
                b.disable()
            # Keep STOP available despite telemetry failure *only* for an
            # independently reauthenticated G08 ADMIN/OPERATOR. A revoked or
            # VIEWER browser must never be shown an enabled mutation control.
            try:
                actor = current_actor(touch=False)
                may_stop = actor is not None and actor.role in (Role.ADMIN, Role.OPERATOR)
            except Exception:
                may_stop = False
            stop_button.enable() if may_stop else stop_button.disable()
            return
        for button, available in (
            (start_button, data.can_start),
            (set_button, data.can_set_target),
            (stop_button, data.can_stop),
        ):
            button.enable() if available else button.disable()
        render_presets(tuple(data.presets_c))
        if data.last_command:
            outcome_label.set_text(
                f"{data.last_command.state.value} · {data.last_command.action} · "
                f"{data.last_command.message}")
        if (actor := current_actor(touch=False)) and actor.role is Role.VIEWER:
            capability_detail_label.set_text(
                "Viewer access is read only — chamber commands are disabled")

    from .pages.dashboard_profiles import DashboardProfileUI
    profile_ui = DashboardProfileUI()

    with ui.row().classes("app-shell no-wrap"):
        with ui.column().classes("sidebar gap-1"):
            render_navigation("/")

        with ui.column().classes("main-area gap-0"):
            with ui.row().classes("topbar"):
                with ui.column().classes("gap-0"):
                    ui.label("Climate Chamber").classes("top-title")
                    ui.label(
                        "Test Control Platform · "
                        f"Signed in: {current_actor().username} ({current_actor().role.value})"
                    ).classes("top-subtitle")
                render_header_extension()
                with ui.row().classes("items-center no-wrap gap-3"):
                    with ui.column().classes("items-end gap-0"):
                        backend_label = ui.label(
                            "● SIMULATION · UNKNOWN" if _rt.hil is None else "● PHYSICAL HIL · UNKNOWN"
                        ).classes("demo-status")
                        backend_id_label = ui.label(
                            f"Backend: {_rt.config.backend_id} · {service.chamber_id}"
                        ).classes("text-xs text-grey-4")
                        clock_label = ui.label("").classes("text-xs text-grey-4")
                    ui.button("Sign out", icon=lucide_icon("logout"), on_click=logout).props("flat dense")

            with ui.column().classes("dashboard gap-0").props('id="dashboard-content"'):
                ui.label(
                    "SIMULATION ONLY — G04/G08-min authorized manual control. Physical hardware I/O is disabled."
                    if _rt.hil is None else
                    f"SUPERVISED PHYSICAL HIL — Vötsch SN {_rt.hil.expected_serial} at {_rt.hil.address}, "
                    f"software envelope {_rt.hil.temperature_min_c:g}–{_rt.hil.temperature_max_c:g} °C. "
                    "A person must be at the chamber; its own controls and emergency stop remain primary."
                ).classes("demo-banner w-full")
                with ui.element("div").classes("top-grid"):
                    with ui.column().classes("panel"):
                        with ui.row().classes("panel-head"):
                            _panel_title("power_settings_new", "Chamber Control")
                            with ui.row().classes("gap-1"):
                                start_button = ui.button(
                                    "Start", icon=lucide_icon("play_arrow"),
                                    on_click=lambda: execute_manual("start")).props(
                                        "color=blue no-caps").disable().classes("toolbar-button")
                                stop_button = ui.button(
                                    "Stop", icon=lucide_icon("stop"),
                                    on_click=lambda: execute_manual("stop")).props(
                                        "color=deep-orange no-caps").disable().classes("toolbar-button")
                        # Identity strip: configured device on one line, then a
                        # status chip separating configuration from verified readback.
                        with ui.column().classes("cc-identity gap-0"):
                            with ui.row().classes("items-center gap-2 no-wrap w-full"):
                                ui.icon(lucide_icon("science" if _rt.hil is None
                                        else "precision_manufacturing")).props('aria-hidden="true"').classes("cc-icon")
                                chamber_name_label = ui.label(
                                    f"Simulator · {service.chamber_id}" if _rt.hil is None
                                    else f"Vötsch chamber · {service.chamber_id}"
                                ).classes("cc-name")
                                chamber_identity_status_label = ui.label(
                                    "Simulation — no physical chamber connected" if _rt.hil is None
                                    else "Configured identity — not yet verified"
                                ).classes("cc-chip")
                            with ui.row().classes("cc-meta items-center gap-3"):
                                with ui.row().classes("items-center gap-1 no-wrap"):
                                    ui.label("IP address").classes("cc-meta-key")
                                    chamber_ip_label = ui.label(
                                        "Not applicable (simulation)" if _rt.hil is None
                                        else _rt.hil.address).classes("cc-meta-value")
                                with ui.row().classes("items-center gap-1 no-wrap"):
                                    ui.label("Serial number").classes("cc-meta-key")
                                    chamber_serial_label = ui.label(
                                        "Not applicable (simulation)" if _rt.hil is None
                                        else _rt.hil.expected_serial).classes("cc-meta-value")
                        # Readout: what the chamber is doing right now.
                        with ui.element("div").classes("cc-readout"):
                            with ui.column().classes("gap-0"):
                                ui.label("Measured").classes("metric-caption")
                                current_label = ui.label("—").classes("metric-value")
                            ui.icon(lucide_icon("arrow_forward")).props('aria-hidden="true"').classes("cc-arrow")
                            with ui.column().classes("gap-0"):
                                ui.label("Setpoint").classes("metric-caption")
                                manual_target_label = ui.label("—").classes(
                                    "metric-value cc-setpoint")
                            with ui.column().classes("cc-state gap-1"):
                                status_label = ui.label("UNKNOWN").classes(
                                    "status-pill state-unknown")
                                quality_label = ui.label("Awaiting telemetry").classes(
                                    "cc-quality")
                        # Target: what the chamber should do.
                        with ui.column().classes("cc-section gap-1"):
                            ui.label("Target").classes("section-title")
                            with ui.row().classes("control-row"):
                                target_input = ui.number(
                                    "Target °C", value=23.0, step=0.5).props(
                                        "outlined dense").classes("control-field")
                                set_button = ui.button(
                                    "Set Target", icon=lucide_icon("thermostat"),
                                    on_click=lambda: execute_manual("set_temperature")).props(
                                        "unelevated color=primary no-caps").disable().classes(
                                            "control-button")
                            # Suggestions only fill the field; nothing is sent.
                            preset_row = ui.row().classes("preset-row")
                        with ui.column().classes("cc-section gap-1"):
                            # Saved profiles: same service/runner as /profiles.
                            profile_ui.render_controls()
                        # Footer: last outcome, envelope and standing safety notes.
                        with ui.column().classes("control-status gap-0"):
                            outcome_label = ui.label("IDLE — no manual command").classes("outcome-line")
                            with ui.row().classes("cc-foot items-center gap-1"):
                                ui.label("Simulated range (not site-certified):" if _rt.hil is None
                                         else "HIL software envelope (not site-certified):")
                                limits_label = ui.label("waiting for backend capabilities").classes(
                                    "font-medium")
                                ui.label("·")
                                ramp_detail_label = ui.label(
                                    "Gradients/modes unavailable; no ramp writes")
                            capability_detail_label = ui.label("Capabilities unverified").classes(
                                "cc-warn")
                            ui.label(
                                "Web STOP is a best-effort control command, not an emergency stop."
                            ).classes("cc-warn")

                    with ui.column().classes("panel"):
                        profile_ui.render_card()

                with ui.column().classes("panel chart-panel"):
                    with ui.row().classes("panel-head"):
                        _panel_title("show_chart", f"Temperature Graph ({_rt.mode})")
                        with ui.row().classes("items-center gap-2"):
                            range_toggle = ui.toggle(["1h", "6h", "12h", "24h"], value="6h").props(
                                "dense no-caps")
                            measured_cb = ui.checkbox("Measured", value=True).props("dense color=blue")
                            target_cb = ui.checkbox("Target", value=True).props("dense color=orange")
                    ui.label("In-memory telemetry cache — NOT a G07 recorded run. Samples may predate disconnection.").classes("text-xs text-grey-7")
                    chart = ui.echart({
                        "animation": False,
                        "grid": {"left": 58, "right": 18, "top": 18, "bottom": 34},
                        "tooltip": {"trigger": "axis"},
                        "legend": {"show": False},
                        "xAxis": {"type": "category", "boundaryGap": False, "data": [],
                                  "axisLabel": {"fontSize": 10}},
                        "yAxis": {"type": "value", "name": "°C",
                                  "min": MIN_TEMP - 10, "max": MAX_TEMP + 10,
                                  "splitLine": {"lineStyle": {"color": "#e8edf2"}}},
                        "series": [
                            {"name": "Measured", "type": "line", "symbol": "none", "data": [],
                             "lineStyle": {"width": 2, "color": "#147bd3"}},
                            {"name": "Target", "type": "line", "step": "end",
                             "symbol": "none", "data": [],
                             "lineStyle": {"type": "dashed", "width": 2, "color": "#ef8429"}},
                        ],
                    }).classes("chart-box")

                    def update_chart() -> None:
                        # Server-owned history is independent of page refresh/close.
                        hours = {"1h": 1, "6h": 6, "12h": 12, "24h": 24}[range_toggle.value]
                        threshold = datetime.now().astimezone() - timedelta(hours=hours)
                        try:
                            recent_samples = service.recent_samples()
                        except Exception:
                            recent_samples = ()
                        series = [sample for sample in recent_samples
                                  if sample.time_utc.astimezone() >= threshold]
                        chart.options["xAxis"]["data"] = [
                            sample.time_utc.astimezone().strftime("%H:%M:%S")
                            for sample in series
                        ]
                        chart.options["series"][0]["data"] = [
                            sample.measured_c for sample in series] if measured_cb.value else []
                        chart.options["series"][1]["data"] = [
                            sample.target_c for sample in series] if target_cb.value else []
                        chart.update()

                    for widget in (range_toggle, measured_cb, target_cb):
                        widget.on("update:model-value", lambda: update_chart())

                with ui.element("div").classes("bottom-grid"):
                    # G03-C editor replaces the former nonpersistent browser draft.
                    with ui.column().classes("panel editor-panel").props('id="profile-editor"'):
                        with ui.row().classes("panel-head"):
                            _panel_title("edit_note", "Profile Editor")
                        ui.label("Profiles are saved in server-owned SQLite revisions.").classes(
                            "text-sm text-grey-7")
                        with ui.row().classes("gap-2 flex-wrap"):
                            for title, icon in (("Open Profiles", "description"),
                                                ("Import CSV", "upload"),
                                                ("Export CSV", "download")):
                                ui.button(title, icon=lucide_icon(icon),
                                          on_click=lambda: ui.navigate.to("/profiles")).props(
                                              "outline no-caps")

                    with ui.column().classes("panel"):
                        with ui.row().classes("panel-head"):
                            _panel_title("storage", "Live Data")
                        live_table = ui.table(
                            columns=_columns([("time", "Time"), ("measured", "Measured"),
                                              ("target", "Target"), ("status", "Quality")]),
                            rows=[], row_key="id", pagination=0).props(
                                "dense flat hide-bottom separator=horizontal").classes(
                                    "small-table w-full")

                    with ui.column().classes("panel").props('id="event-log"'):
                        with ui.row().classes("panel-head"):
                            _panel_title("list_alt", "Live Telemetry Notes")
                        ui.label("For authoritative run events and recordings, use Profiles "
                                 "and Run History.").classes("text-xs text-grey-7")

    def refresh() -> None:
        if not require_authenticated_page(touch=False):
            return
        view = safe_view(service)
        display = project_telemetry(view)
        capability = project_capabilities(view)
        identity = view.identity
        chamber_details = project_chamber_identity(
            view, configured_address=_rt.hil.address if _rt.hil is not None else None,
            expected_serial=_rt.hil.expected_serial if _rt.hil is not None else None,
            physical_backend_id=_rt.config.backend_id,
        )
        chamber_name_label.set_text(chamber_details.chamber)
        chamber_ip_label.set_text(chamber_details.ip_address)
        chamber_serial_label.set_text(chamber_details.serial_number)
        chamber_identity_status_label.set_text(chamber_details.identity_status)
        identity_tone = ("ok" if chamber_details.identity_status == "Live identity verified"
                         else "sim" if _rt.hil is None else "warn")
        chamber_identity_status_label.classes(replace=f"cc-chip {identity_tone}")
        backend_label.set_text(f"● {display.mode} · {display.quality} · {display.operation}")
        backend_id_label.set_text(
            f"Backend: {identity.backend_id} · {view.chamber_id}" if identity
            else f"Backend: awaiting status · {view.chamber_id}"
        )
        current_label.set_text(display.measured)
        manual_target_label.set_text(display.setpoint)
        status_label.set_text(display.operation)
        state_tone = {"RUNNING": "run", "STOPPED": "stop", "FAULT": "fault"}.get(
            display.operation, "unknown")
        status_label.classes(replace=f"status-pill state-{state_tone}")
        good = display.quality == "GOOD"
        quality_label.set_text(f"{display.quality} · {display.sampled_utc}" if good
                               else f"{display.quality} · {display.message}")
        quality_label.classes(replace="cc-quality" if good else "cc-quality bad")
        limits_label.set_text(capability.temperature_range)
        capability_detail_label.set_text(
            "SIMULATED manual control — requires operator lease and fresh readback; "
            "physical device writes disabled"
            if identity and identity.is_simulation and view.capabilities
            else "PHYSICAL HIL manual control — requires operator lease and fresh device readback"
            if identity and _rt.hil is not None and view.capabilities
            else capability.controls_locked_reason)
        ramp_detail_label.set_text(f"Ramp up: {capability.ramp_up} · "
                                   f"ramp down: {capability.ramp_down}")
        if view.capabilities:
            chart.options["yAxis"]["min"] = view.capabilities.temperature_min_c - 10
            chart.options["yAxis"]["max"] = view.capabilities.temperature_max_c + 10
        clock_label.set_text(f"Sample: {display.sampled_utc}")
        update_chart()
        try:
            recent = service.recent_samples()[-12:]
        except Exception:
            recent = ()
        live_table.update_rows([{
            "id": str(index), "time": s.time_utc.astimezone().strftime("%H:%M:%S"),
            "measured": f"{s.measured_c:.1f}",
            "target": f"{s.target_c:.1f}" if s.target_c is not None else "—",
            "status": "SIMULATED" if identity is None or identity.is_simulation else "PHYSICAL",
        } for index, s in enumerate(recent)])

    ui.timer(1.0, refresh, immediate=False)
    ui.timer(1.0, refresh_manual, immediate=False)
    refresh()
    refresh_manual()
    profile_ui.begin_refresh()


def _render_lan_switch_panel() -> None:
    """ADMIN: allow physical chambers on this LAN server (no restart needed)."""
    registry = chamber_registry()
    with ui.column().classes("panel gap-3"):
        _panel_title("lan", "Physical chambers over LAN")
        if not registry.lan_relevant:
            ui.label("This server is not in LAN mode; the switch does not apply here."
                     ).classes("text-sm text-grey-7")
        ui.label("Allowed by default. When off, adding or reconnecting a physical "
                 "chamber is refused on this LAN server. Takes effect immediately for "
                 "the next add or reconnect; chambers already connected stay connected. "
                 "Saved on the server and kept across restarts.").classes("text-sm")
        if registry.lan_locked:
            ui.label("Locked off: the server was started with CHAMBER_HIL_ALLOW_LAN=0. "
                     "Restart without it to change this here.").classes(
                         "font-bold text-negative")
        status = ui.label().classes("font-bold")
        allow = ui.switch("Allow physical chambers over LAN",
                          value=registry.lan_allowed)
        password = ui.input("Administrator password to save LAN setting",
                            password=True).props(
            "autocomplete=current-password").classes("w-full")
        if registry.lan_locked:
            allow.disable()
            password.disable()

        def show() -> None:
            status.set_text("Current: " + ("ALLOWED" if registry.lan_allowed else "REFUSED"))
        show()

        async def save() -> None:
            if not require_authenticated_page(touch=False):
                return
            session, csrf = active_tokens()
            try:
                await registry.set_allow_lan(session, csrf, password.value or "",
                                             bool(allow.value))
            except Exception as exc:
                ui.notify(f"Not saved: {exc}", color="negative", multi_line=True)
                allow.value = registry.lan_allowed
                return
            finally:
                password.value = ""
            show()
            ui.notify("Physical chambers over LAN " +
                      ("allowed" if registry.lan_allowed else "refused"), color="positive")

        save_button = ui.button("Save LAN setting", icon=lucide_icon("save"), on_click=save).props(
            "outline no-caps")
        if registry.lan_locked:
            save_button.disable()


@ui.page("/admin")
def admin_page() -> None:
    """Operator-lease administration, separate from routine chamber control."""
    if not require_authenticated_page():
        return
    actor = current_actor()
    if actor is None or actor.role not in (Role.ADMIN, Role.OPERATOR):
        ui.navigate.to("/")
        return
    try:
        service = get_dashboard_service()
    except ChamberSafetyError:
        ui.navigate.to("/chambers")  # nothing online: recover a chamber there
        return
    # Bind this page to ONE chamber for its whole lifetime: handlers
    # never follow a later selection change in another tab. With no chamber
    # online the page still serves accounts, security and the LAN switch,
    # and reloads with the live chamber once it is reconnected.
    _rt = chamber_runtime(service.chamber_id) if chamber_online(service.chamber_id) else None
    if service.chamber_id:
        watch_chamber_runtime(_REGISTRY, service.chamber_id)

    async def execute_lease_action(action: str) -> None:
        if not require_authenticated_page(touch=False):
            return
        if _rt is None:
            ui.notify("Chamber is offline — see the Chambers page", color="negative")
            return
        session, csrf = active_tokens()
        outcome_label.set_text(f"PENDING — {action}")
        try:
            result = await asyncio.to_thread(
                _rt.manual.command, session, csrf, service.chamber_id, action)
        except Exception as exc:
            from .security.auth import AuthenticationError, AuthorizationError
            denied = isinstance(exc, (AuthenticationError, AuthorizationError))
            outcome_label.set_text(
                f"{'REJECTED' if denied else 'UNKNOWN'} — "
                f"{'permission denied' if denied else 'server result unverified'} "
                f"({type(exc).__name__})")
            ui.notify("Lease action denied" if denied else "Lease result unverified",
                      color="negative")
            return
        outcome_label.set_text(
            f"{result.state.value} · {result.action} · {result.message}")
        if result.state.value != "CONFIRMED":
            ui.notify(result.message, color="warning")
        refresh_lease()

    async def confirm_handover() -> None:
        takeover_dialog.close()
        await execute_lease_action("handover")

    async def confirm_reconciliation() -> None:
        reconcile_dialog.close()
        await execute_lease_action("reconcile")

    def refresh_lease() -> None:
        if not require_authenticated_page(touch=False):
            return
        try:
            if _rt is None:
                raise ChamberSafetyError("chamber offline")
            data = _rt.manual.view(active_tokens()[0], service.chamber_id)
        except Exception:
            offline = _rt is None
            lease_label.set_text("Lease state: OFFLINE" if offline else "Lease state: UNKNOWN")
            health_label.set_text(service.view().error if offline
                                  else "Controller status unavailable")
            outcome_label.set_text("OFFLINE — no chamber connected" if offline
                                   else "UNKNOWN — lease status unavailable")
            for button in (claim_button, release_button, handover_button,
                           reconcile_button):
                button.disable()
            return

        if data.owner is None:
            lease_label.set_text("Lease state: RELEASED · no operator owns control")
        else:
            relationship = "you hold control" if data.owned_by_actor else "owned by another user"
            lease_label.set_text(
                f"Lease state: CLAIMED · owner {data.owner} · {relationship}")
        health_label.set_text(
            f"Controller: {data.controller_state} · "
            f"{'connected' if data.connected else 'disconnected'} · "
            f"generation {data.controller_generation} · "
            f"{'verified STOP — Start can recheck and rearm' if data.stop_latched and data.controller_state == 'VERIFIED_STOPPED' else 'STOP/reconciliation required' if data.stop_latched else 'fence clear'}")
        claim_ready = (
            data.can_stop and data.owner is None and data.connected and
            not data.stop_latched and
            data.controller_state in ("VERIFIED_STOPPED", "RUNNING") and
            data.dashboard.quality.value == "GOOD"
        )
        for button, available in (
            (claim_button, claim_ready),
            (release_button, data.can_stop and data.owned_by_actor),
            (handover_button, data.can_handover),
            (reconcile_button, data.can_reconcile),
        ):
            button.enable() if available else button.disable()
        if data.last_command:
            outcome_label.set_text(
                f"{data.last_command.state.value} · {data.last_command.action} · "
                f"{data.last_command.message}")

    async def set_user_pin() -> None:
        if not require_authenticated_page(touch=False):
            return
        try:
            session, csrf = active_tokens()
            await asyncio.to_thread(
                get_security().configure_user_pin, session, csrf,
                confirm_password.value, pin_account.value, user_pin.value)
        except (AuthenticationError, AuthorizationError, ValueError):
            ui.notify("PIN enrollment denied. Check administrator password and account.",
                      color="negative")
            return
        confirm_password.value = ""
        user_pin.value = ""
        ui.notify("PIN enrolled. Sessions for that account were revoked.", color="positive")
        if pin_account.value.casefold() == actor.username.casefold():
            logout()

    async def update_admin_password() -> None:
        if not require_authenticated_page(touch=False):
            return
        if new_password.value != repeat_password.value:
            ui.notify("New passwords do not match.", color="negative")
            return
        try:
            session, csrf = active_tokens()
            await asyncio.to_thread(
                get_security().change_password, session, csrf,
                old_password.value, new_password.value)
        except (AuthenticationError, AuthorizationError, ValueError):
            ui.notify("Password change denied. Verify the current password "
                      "and password length.", color="negative")
            return
        old_password.value = ""
        new_password.value = ""
        repeat_password.value = ""
        ui.notify("Administrator password changed. Sign in again.", color="positive")
        logout()

    async def update_admin_username() -> None:
        if not require_authenticated_page(touch=False):
            return
        try:
            session, csrf = active_tokens()
            await asyncio.to_thread(
                get_security().change_admin_username, session, csrf,
                rename_password.value, new_username.value)
        except (AuthenticationError, AuthorizationError, ValueError):
            ui.notify("Account rename denied. Verify password and username.",
                      color="negative")
            return
        rename_password.value = ""
        ui.notify("Administrator account renamed. Sign in again.", color="positive")
        logout()

    def account_rows() -> list[dict[str, str]]:
        session = active_tokens()[0]
        return [{
            "username": account.username,
            "role": account.role.value,
            "status": "Enabled" if account.enabled else "Disabled",
        } for account in get_security().list_users(session)]

    async def create_account() -> None:
        if not require_authenticated_page(touch=False):
            return
        if account_password.value != account_password_repeat.value:
            ui.notify("New account passwords do not match.", color="negative")
            return
        try:
            session, csrf = active_tokens()
            await asyncio.to_thread(
                get_security().create_user, session, csrf,
                account_username.value, account_password.value,
                Role(account_role.value),
            )
            rows = await asyncio.to_thread(account_rows)
        except (AuthenticationError, AuthorizationError, ValueError):
            ui.notify(
                "User creation denied. Check the username, password length, and role.",
                color="negative",
            )
            return
        account_username.value = ""
        account_password.value = ""
        account_password_repeat.value = ""
        accounts_table.update_rows(rows)
        ui.notify("User created and enabled.", color="positive")

    async def apply_security_profile() -> None:
        if not require_authenticated_page(touch=False):
            return
        try:
            session, csrf = active_tokens()
            await asyncio.to_thread(
                get_security().set_security_profile, session, csrf,
                confirm_password.value, SecurityProfile(profile_select.value))
        except (AuthenticationError, AuthorizationError, ValueError):
            ui.notify("Security profile change denied. Verify password and PIN setup.",
                      color="negative")
            return
        confirm_password.value = ""
        ui.notify("Security profile saved. All sessions must sign in again.",
                  color="positive")
        logout()

    with ui.row().classes("app-shell no-wrap"):
        with ui.column().classes("sidebar gap-1"):
            render_navigation("/admin")
        with ui.column().classes("main-area gap-0"):
            with ui.row().classes("topbar"):
                with ui.column().classes("gap-0"):
                    ui.label("Admin").classes("top-title")
                    ui.label(
                        f"{_rt.mode.upper() if _rt else 'OFFLINE'} · Chamber administration · Signed in: {actor.username} "
                        f"({actor.role.value})").classes("top-subtitle")
                ui.button("Sign out", icon=lucide_icon("logout"), on_click=logout).props("flat dense")

            with ui.column().classes("dashboard gap-3"):
                ui.label(
                    "Dashboard Start and Set Target automatically claim an available "
                    "operator lease. A verified normal STOP can be followed by "
                    "another Start without Admin reconciliation. "
                    "This page is for lease handover and recovery from uncertain "
                    "or faulted chamber states."
                ).classes("demo-banner w-full")
                with ui.column().classes("panel gap-3"):
                    _panel_title("admin_panel_settings", "Operator Lease")
                    lease_label = ui.label(
                        "Lease state: RELEASED · no operator owns control").classes(
                            "text-lg font-medium")
                    health_label = ui.label("Controller: UNKNOWN").classes(
                        "text-sm text-grey-8")
                    with ui.row().classes("control-row wrap"):
                        claim_button = ui.button(
                            "Claim", icon=lucide_icon("lock"),
                            on_click=lambda: execute_lease_action("claim")).props(
                                "unelevated color=primary no-caps").disable().classes(
                                    "control-button")
                        release_button = ui.button(
                            "Release", icon=lucide_icon("lock_open"),
                            on_click=lambda: execute_lease_action("release")).props(
                                "outline no-caps").disable().classes("control-button")
                    with ui.row().classes("control-row wrap"):
                        handover_button = ui.button(
                            "Admin takeover", icon=lucide_icon("swap_horiz"),
                            on_click=lambda: takeover_dialog.open()).props(
                                "outline no-caps").disable().classes("control-button")
                        reconcile_button = ui.button(
                            "Admin reconcile STOP", icon=lucide_icon("verified_user"),
                            on_click=lambda: reconcile_dialog.open()).props(
                                "outline no-caps").disable().classes("control-button")
                    outcome_label = ui.label("IDLE — lease is released by default").classes(
                        "outcome-line")
                    ui.label(
                        "Releasing ownership does not STOP the chamber. STOP remains available "
                        "from the Dashboard to an authorized user regardless of lease ownership."
                    ).classes("text-xs text-orange-9")

                with ui.dialog() as takeover_dialog:
                    with ui.card():
                        ui.label(
                            "Transfer operator ownership to this administrator?").classes(
                                "font-bold")
                        ui.label("This fences queued commands from the prior operator. "
                                 "It does not STOP the chamber or make it safe.")
                        with ui.row():
                            ui.button("Cancel", on_click=takeover_dialog.close)
                            ui.button("Confirm takeover", on_click=confirm_handover).props(
                                "color=deep-orange")
                with ui.dialog() as reconcile_dialog:
                    with ui.card():
                        ui.label("Confirm STOP reconciliation").classes("font-bold")
                        ui.label("Only reconcile after independently checking the device is "
                                 "stopped. This is not hardware certification.")
                        with ui.row():
                            ui.button("Cancel", on_click=reconcile_dialog.close)
                            ui.button("Confirm reconcile",
                                      on_click=confirm_reconciliation).props(
                                          "color=deep-orange")

                if actor.role is Role.ADMIN:
                    with ui.column().classes("panel gap-3"):
                        _panel_title("manage_accounts", "Administrator Credentials")
                        ui.label(
                            "Factory setup uses admin / admin and PIN 12345678. "
                            "Changing both is strongly recommended, but factory "
                            "credential warnings do not block saving or control. "
                            "Changes are permanent, "
                            "hashed in the security database, and revoke active sessions."
                        ).classes("text-sm text-orange-9")
                        weak_pw, weak_pin = get_security().factory_credentials_active()
                        ui.label(
                            "Administrator password: " +
                            ("Factory default — change required" if weak_pw
                             else "Changed — retained across server restarts")
                        ).classes("font-bold text-negative" if weak_pw
                                  else "text-sm")
                        ui.label(
                            "Administrator PIN: " +
                            ("Factory default — change required" if weak_pin
                             else "Changed — retained across server restarts")
                        ).classes("font-bold text-negative" if weak_pin
                                  else "text-sm")
                        ui.label(
                            "Credentials database on this server: " +
                            str(get_security().database)
                        ).classes("text-xs text-grey-7")
                        ui.label(
                            "If a different password works after a restart, check "
                            "whether the server is running under another OS account "
                            "or with a different CHAMBER_SECURITY_DIR. Preserve "
                            "this database when updating or reinstalling."
                        ).classes("text-xs text-grey-7")
                        old_password = ui.input(
                            "Current administrator password", password=True).props(
                                "autocomplete=current-password").classes("w-full")
                        new_password = ui.input(
                            "New administrator password (12+ bytes)",
                            password=True).props(
                                "autocomplete=new-password").classes("w-full")
                        repeat_password = ui.input(
                            "Repeat new administrator password", password=True).props(
                                "autocomplete=new-password").classes("w-full")
                        ui.button("Change password", icon=lucide_icon("lock_reset"),
                                  on_click=update_admin_password).props(
                                      "outline no-caps")
                        new_username = ui.input(
                            "New administrator username", value=actor.username).classes(
                                "w-full")
                        rename_password = ui.input(
                            "Current password to rename administrator",
                            password=True).props(
                                "autocomplete=current-password").classes("w-full")
                        ui.button("Change username", icon=lucide_icon("person"),
                                  on_click=update_admin_username).props(
                                      "outline no-caps")
                        ui.label(
                            "To change the PIN, use Enroll account PIN below. "
                            "Each credential change requires administrator authentication."
                        ).classes("text-xs")
                    with ui.column().classes("panel gap-3"):
                        _panel_title("group_add", "User Accounts")
                        ui.label(
                            "Create a separate enabled Operator or Viewer account. "
                            "Account changes are authorized server-side and written to "
                            "the security audit log."
                        ).classes("text-sm")
                        accounts_table = ui.table(
                            columns=[
                                {"name": "username", "label": "Username",
                                 "field": "username", "align": "left"},
                                {"name": "role", "label": "Role",
                                 "field": "role", "align": "left"},
                                {"name": "status", "label": "Status",
                                 "field": "status", "align": "left"},
                            ],
                            rows=account_rows(),
                            row_key="username",
                        ).classes("w-full")
                        account_username = ui.input(
                            "New account username"
                        ).props("autocomplete=off").classes("w-full")
                        account_role = ui.select(
                            {
                                Role.OPERATOR.value: "Operator — chamber control",
                                Role.VIEWER.value: "Viewer — read only",
                                Role.ADMIN.value: "Administrator — full access",
                            },
                            value=Role.OPERATOR.value,
                            label="New account role",
                        ).classes("w-full")
                        account_password = ui.input(
                            "New account password (12+ bytes)", password=True
                        ).props("autocomplete=new-password").classes("w-full")
                        account_password_repeat = ui.input(
                            "Repeat new account password", password=True
                        ).props("autocomplete=new-password").classes("w-full")
                        ui.button(
                            "Create enabled user", icon=lucide_icon("person_add"),
                            on_click=create_account,
                        ).props("outline no-caps")
                    with ui.column().classes("panel gap-3"):
                        _panel_title("security", "Security Profiles")
                        ui.label(
                            "Security profile controls authentication and session lifetime; "
                            "it never disables controller safety, STOP fencing, audit or "
                            "network listener restrictions."
                        ).classes("text-sm")
                        active_profile = get_security().get_security_profile()
                        ui.label("Active profile: " + active_profile.value).classes(
                            "font-bold")
                        profile_select = ui.select({
                            "general": "General — existing G08 security (30 min / 8 h)",
                            "isolated_lan": "Isolated LAN — PIN, no session timeouts",
                            "large_network": "Large network — password, 1 h / 12 h",
                        }, value=active_profile.value, label="Security profile").classes(
                            "w-full")
                        ui.label(
                            "Isolated LAN is intended for a physically controlled single-PC "
                            "installation. PIN-only access is weaker; manually lock the "
                            "workstation when unattended. The server cannot guarantee "
                            "browser-cookie persistence after storage clearing."
                        ).classes("text-xs text-orange-9")
                        pin_account = ui.input(
                            "Account to enroll for PIN login",
                            value=actor.username).classes("w-full")
                        user_pin = ui.input("New 6–12 digit PIN", password=True).props(
                            "autocomplete=off inputmode=numeric").classes("w-full")
                        confirm_password = ui.input(
                            "Current administrator password (required to apply changes)",
                            password=True).props(
                                "autocomplete=current-password").classes("w-full")
                        with ui.row().classes("control-row wrap"):
                            ui.button("Enroll account PIN", icon=lucide_icon("pin"),
                                      on_click=set_user_pin).props("outline no-caps")
                            ui.button("Apply security profile", icon=lucide_icon("verified_user"),
                                      on_click=lambda: security_confirm.open()).props(
                                          "unelevated no-caps")
                        with ui.dialog() as security_confirm:
                            with ui.card():
                                ui.label("Confirm security profile change").classes(
                                    "font-bold")
                                ui.label("All users will be logged out immediately. "
                                         "Switching to PIN mode reduces sign-in security "
                                         "but never authorizes physical chamber operations.")
                                with ui.row():
                                    ui.button("Cancel", on_click=security_confirm.close)
                                    async def confirm_profile_change():
                                        security_confirm.close()
                                        await apply_security_profile()
                                    ui.button("Confirm", on_click=confirm_profile_change)
                    _render_lan_switch_panel()

    ui.timer(1.0, refresh_lease, immediate=False)
    refresh_lease()


# G03-C profile route is registered during module import for all Windows entrypoints.
from .pages import profiles as _profile_editor_page  # noqa: E402,F401

def run() -> None:
    # TLS, peer ACL and exact Origin are mandatory for explicit LAN mode.
    # Physical Vötsch I/O requires a CHAMBER_HIL_* authorization and loopback mode.
    from .security.nicegui import deployment_policy
    options = {}
    if deployment_policy.is_lan:
        options = {"ssl_certfile": str(deployment_policy.certfile),
                   "ssl_keyfile": str(deployment_policy.keyfile)}
    ui.run(title="Climate Chamber — NO CHAMBER ONLINE" if _default_runtime is None
           else "Climate Chamber — server simulation" if _HIL is None
           else "Climate Chamber — PHYSICAL (operational mode)" if _LAB is not None and _LAB.independent_watchdog
            else "Climate Chamber — PHYSICAL (isolated lab mode)" if _LAB is not None
           else "Climate Chamber — SUPERVISED PHYSICAL HIL",
           host=deployment_policy.bind_host, port=deployment_policy.port,
           reload=False, show=False, storage_secret=cookie_secret(),
           session_middleware_kwargs={
               "same_site": "strict",
               # The DB enforces General/Large timeouts. A persistent browser
               # cookie allows isolated workstation sessions to remain logged in.
               "max_age": 10 * 365 * 24 * 3600,
               "https_only": deployment_policy.is_lan,
           }, **options)


if __name__ == "__main__":
    run()
