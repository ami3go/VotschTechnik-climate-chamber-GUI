"""G03-C NiceGUI profile editor; persistent data belongs only to ProfileStore.

Only profile metadata/step drafts live in page closures. Saved revisions may
be run only in simulation through the server-owned ProfileExecutionService;
there are no browser-local authoritative copies or automatic profile starts.
"""
from __future__ import annotations

import asyncio
import os
from functools import lru_cache
from pathlib import Path

from nicegui import ui

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.security.auth import AuthenticationError, AuthorizationError, Role
from chamber_web.security.guards import Permission
from chamber_web.security.nicegui import (active_tokens, current_actor, get_security,
                                          require_authenticated_page,
                                          require_browser_permission)
from chamber_web.domain.profile import MAX_BYTES, format_digital_outputs
from chamber_web.persistence.profiles import (
    ProfileConflictError, ProfileNotFoundError, ProfileStore,
)
from chamber_web.services.automotive_profile_templates import (
    candidate_draft, method_templates, standard_templates,
)
from chamber_web.services.automotive_partial_profiles import (
    PARTIAL_METHOD_IDS, assess_partial_coverage, partial_candidate_draft,
)
from chamber_web.services.profile_editor import (
    DuplicateProfileError, EditorDraft, ProfileEditorService,
    compatibility_warnings,
)
from chamber_web.services.profile_execution import ProfileExecutionService, RunView
from chamber_web.services.profile_runtime import ProfileRunRuntime, run_journal_directory


def default_database_path() -> Path:
    """Trusted process-owned storage, never a user/browser-selected pathname."""
    configured = os.environ.get("CHAMBER_PROFILE_DB")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        from chamber_web.windows_runtime import state_dir
        return state_dir() / "profiles.sqlite3"
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / (
        "climate-chamber/profiles.sqlite3"
    )


@lru_cache(maxsize=4)
def _profile_store(path: str) -> ProfileStore:
    return ProfileStore(Path(path))


@lru_cache(maxsize=64)
def _editor_for(chamber_id: str, path: str) -> ProfileEditorService:
    # Profiles are stored per chamber_id in one shared, server-owned database.
    return ProfileEditorService(_profile_store(path), chamber_id)


def get_profile_editor_service(chamber_id: str | None = None) -> ProfileEditorService:
    """Profile editor for one chamber; default: the page's selected chamber.

    The chamber id always comes from the server composition root, never from
    browser input.
    """
    if chamber_id is None:
        from chamber_web.main import get_dashboard_service
        chamber_id = get_dashboard_service().view().chamber_id
    return _editor_for(chamber_id, str(default_database_path()))


def _clear_editor_cache() -> None:
    _editor_for.cache_clear()
    _profile_store.cache_clear()


get_profile_editor_service.cache_clear = _clear_editor_cache


_profile_runtime: ProfileRunRuntime | None = None
# Default-chamber service slot (historical name; tests may inject one here).
_execution_service: ProfileExecutionService | None = None
# Other chambers' services (MC-06). Each is also attached to its runtime so
# chamber removal and server shutdown STOP its run.
_execution_services: dict[str, ProfileExecutionService] = {}


def get_profile_runtime() -> ProfileRunRuntime:
    """Composition-owned G07 journal; reconciled once before runs are accepted."""
    global _profile_runtime
    if _profile_runtime is None:
        _profile_runtime = ProfileRunRuntime(run_journal_directory())
    return _profile_runtime


def get_profile_execution_service(chamber_id: str | None = None) -> ProfileExecutionService:
    """One server-owned runner host per chamber; mode comes from launch config only."""
    global _execution_service
    import importlib
    main = importlib.import_module("chamber_web.main")
    resolve = getattr(main, "resolve_chamber_id", None)
    cid = resolve(chamber_id) if resolve is not None else None
    default = main.default_chamber_id() if hasattr(main, "default_chamber_id") else None
    is_default = cid is None or cid == default
    if cid is not None and hasattr(main, "chamber_runtime"):
        chamber = main.chamber_runtime(cid)  # refuses a removed/offline chamber
        if is_default and _execution_service is not None and getattr(
                _execution_service, "_attached_runtime", None) in (None, chamber):
            return _execution_service
        if chamber.execution_service is not None:
            return chamber.execution_service
    elif is_default and _execution_service is not None:
        return _execution_service
    # Explicit chamber for the real composition root; the historical
    # zero-argument accessors for an isolated stub composition.
    args = (cid,) if cid is not None else ()
    editor = get_profile_editor_service(*args)
    runtime = get_profile_runtime()
    security = get_security()
    manual_guard = main.get_profile_manual_guard(*args)
    # Isolated GUI tests may swap the login SecurityStore without
    # rebuilding the process-level manual composition. Do not bind a
    # guard using mismatched credentials; production always shares one.
    if manual_guard._security is not security:
        manual_guard = None
    service = ProfileExecutionService(
        main.get_dashboard_service(*args).manager, editor.store, security,
        editor.chamber_id, simulation=main.profile_execution_is_simulation(*args),
        sink_factory=runtime.sink_factory,
        start_blocker=runtime.start_blocker,
        supervised=main.profile_execution_supervision(*args),
        manual_guard=manual_guard,
        lab=main.profile_execution_lab(*args),
        operational_supervisor=(lambda: main.get_supervision_host(cid)) if cid is not None
        else main.get_supervision_host,
    )
    if cid is not None and hasattr(main, "attach_profile_execution"):
        main.attach_profile_execution(cid, service)
    if is_default:
        _execution_service = service
    else:
        _execution_services[cid] = service
    return service


async def shutdown_profile_execution() -> None:
    """Server shutdown hook: STOP active runs not owned by a chamber runtime.

    Runtime-attached services are STOPped by their chamber's close().
    """
    global _execution_service
    services = [_execution_service, *_execution_services.values()]
    _execution_service = None
    _execution_services.clear()
    for service in services:
        if service is not None and getattr(service, "_attached_runtime", None) is None:
            await service.shutdown()


_RUN_ERRORS = (ChamberSafetyError, AuthenticationError, AuthorizationError,
               ValueError, ProfileNotFoundError)


def _grid_columns() -> list[dict]:
    return [
        {"field": "step", "headerName": "#", "editable": False, "width": 65,
         "pinned": "left"},
        {"field": "enabled", "headerName": "Use", "editable": True,
         "cellEditor": "agCheckboxCellEditor", "cellRenderer": "agCheckboxCellRenderer",
         "width": 90},
        {"field": "target_temperature_c", "headerName": "Target °C", "editable": True,
         "width": 120},
        {"field": "ramp_up_c_per_min", "headerName": "Ramp up °C/min", "editable": True,
         "width": 145},
        {"field": "ramp_down_c_per_min", "headerName": "Ramp down °C/min",
         "editable": True, "width": 150},
        {"field": "tolerance_c", "headerName": "Tolerance °C", "editable": True,
         "width": 135},
        {"field": "stabilize_s", "headerName": "Stabilize s", "editable": True,
         "width": 130},
        {"field": "dwell_s", "headerName": "Dwell s", "editable": True, "width": 110},
        {"field": "reach_timeout_s", "headerName": "Reach timeout s",
         "editable": True, "width": 160},
        {"field": "chamber_run", "headerName": "Chamber run", "editable": True,
         "cellEditor": "agSelectCellEditor",
         "cellEditorParams": {"values": ["UNCHANGED", "ON", "OFF"]}, "width": 145},
        {"field": "compressed_air", "headerName": "Compressed air", "editable": True,
         "cellEditor": "agSelectCellEditor",
         "cellEditorParams": {"values": ["UNCHANGED", "ON", "OFF"]}, "width": 155},
        {"field": "dryer", "headerName": "Dryer", "editable": True,
         "cellEditor": "agSelectCellEditor",
         "cellEditorParams": {"values": ["UNCHANGED", "ON", "OFF"]}, "width": 125},
        {"field": "digital_outputs", "headerName": "Other outputs", "editable": True,
         "headerTooltip": "Use number=ON;number=OFF (outputs 1, 7 and 8 have named columns)",
         "width": 180},
        {"field": "notes", "headerName": "Description / notes", "editable": True,
         "minWidth": 200, "flex": 1},
    ]


def _rows(draft: EditorDraft) -> list[dict]:
    rows = []
    for step in draft.profile.steps:
        row = {}
        for key, value in vars(step).items():
            if key == "digital_outputs":
                row[key] = format_digital_outputs(value)
            elif value is not None and key not in (
                "enabled", "step", "notes", "chamber_run", "compressed_air", "dryer"
            ):
                row[key] = str(value)
            else:
                row[key] = value if value is not None else ""
        rows.append(row)
    return rows


# Starting values for library templates whose source leaves a value to the
# test plan (None = fixed by the source and must not be overridden).
_LIBRARY_STARTING_VALUES: dict[str, dict[str, float]] = {
    "ISO-COLD-OP": {"target": -40},
    "ISO-HOT-OP": {"target": 85},
    "IEC-COLD-METHOD": {"target": -25, "dwell": 7200},
    "IEC-DRY-HEAT-METHOD": {"target": 85, "dwell": 7200},
    "ISO-STEP": {"tmin": -40, "tmax": 85, "dwell": 1800},
    "LV-K-02": {"dwell": 600},
    "LV-K-03": {"dwell": 172800},
}


def profile_preview_points(steps) -> tuple[list[list[float]], float]:
    """Approximate temperature-over-time points for the editor preview.

    Display only, never used for execution: enabled steps in order; the ramp
    takes |delta| / gradient minutes when that gradient is set, otherwise it is
    drawn as an immediate change. Then the step holds for stabilize + dwell.
    Waiting to reach the target (up to the reach timeout) is not modelled.
    """
    points: list[list[float]] = []
    t = 0.0
    previous: float | None = None
    for step in steps:
        if not step.enabled:
            continue
        target = float(step.target_temperature_c)
        if previous is not None and target != previous:
            gradient = (step.ramp_up_c_per_min if target > previous
                        else step.ramp_down_c_per_min)
            if gradient is not None and float(gradient) > 0:
                t += abs(target - previous) / float(gradient)
        points.append([round(t, 2), target])
        t += (float(step.stabilize_s) + float(step.dwell_s)) / 60.0
        points.append([round(t, 2), target])
        previous = target
    return points, t


@ui.page("/profiles")
def profiles_page() -> None:
    if not require_authenticated_page():
        return
    service = get_profile_editor_service()
    execution = get_profile_execution_service()
    can_mutate = current_actor().role in (Role.ADMIN, Role.OPERATOR)

    def require_read() -> None:
        # Session, role, CSRF and revocation are rechecked at event dispatch.
        require_browser_permission(Permission.READ, service.chamber_id)

    def require_edit() -> None:
        require_browser_permission(Permission.PROFILE_EDIT, service.chamber_id)
    draft = service.new_draft()
    selected_step = 0
    offset = 0
    columns = _grid_columns()

    def notice_error(exc: Exception) -> None:
        ui.notify(str(exc), color="negative", timeout=7000)

    def show_warnings() -> None:
        try:
            from chamber_web.main import get_dashboard_service
            caps = get_dashboard_service(service.chamber_id).view().capabilities
        except (RuntimeError, AttributeError, ValueError, OSError):
            caps = None
        warnings = compatibility_warnings(draft.profile, caps)
        compatibility_label.set_text(
            "Capability preview: " + ("; ".join(warnings[:6]) if warnings
                                      else "no reported capability mismatches") +
            (" (more issues omitted)" if len(warnings) > 6 else "")
        )

    def populate() -> None:
        nonlocal selected_step
        selected_step = min(selected_step, len(draft.profile.steps) - 1)
        grid.options["rowData"] = _rows(draft)
        for col in columns:
            if col["field"] != "step":
                col["editable"] = not draft.read_only and can_mutate
        # Grow with the steps instead of a large empty box (scrolls past ~10 rows).
        grid.style(replace=f"height:{min(440, 50 + 42 * max(1, len(draft.profile.steps)))}px")
        grid.update()
        update_preview()
        name_input.value = draft.profile.name
        description_input.value = draft.profile.description
        repeat_input.value = draft.profile.repeat_count
        for widget in (name_input, description_input, repeat_input):
            if draft.read_only or not can_mutate:
                widget.disable()
            else:
                widget.enable()
        for button in mutation_buttons:
            if draft.read_only or not can_mutate:
                button.disable()
            else:
                button.enable()
        status_label.set_text(
            ("LIBRARY TEMPLATE · review the steps, then Save as new profile to run it · "
             if service.is_library_template(draft) else "") +
            ("New / unsaved" if draft.profile_id is None else
             f"ID {draft.profile_id} · loaded revision {draft.viewed_revision} "
             f"/ head at open {draft.expected_revision}") +
            (" · READ ONLY HISTORY" if draft.read_only else "") +
            (" · UNSAVED CHANGES" if draft.dirty else "")
        )
        provenance_label.set_text(
            draft.profile.migration_warning or
            "Canonical v2 · null gradients and UNCHANGED outputs issue no request"
        )
        version_input.value = draft.viewed_revision or 1
        show_warnings()

    def update_preview() -> None:
        points, total_min = profile_preview_points(draft.profile.steps)
        preview_chart.options["series"][0]["data"] = points
        preview_chart.update()
        enabled = sum(1 for step in draft.profile.steps if step.enabled)
        hours, minutes = divmod(int(round(total_min)), 60)
        repeats = draft.profile.repeat_count or 1
        preview_summary.set_text(
            f"{enabled} active step{'s' if enabled != 1 else ''} · "
            f"≈ {hours} h {minutes:02d} min per pass"
            + (f" · × {repeats} repeats" if repeats > 1 else "")
            + " · ramps from set gradients; reach waits not included")

    def refresh_library() -> None:
        require_read()
        profiles = service.profiles(limit=100, offset=offset)
        choices = {
            p.profile_id: f"{p.name} · rev {p.current_revision} · {p.updated_at_utc[:19]}"
            for p in profiles
        }
        profile_select.options = choices
        profile_select.update()
        count_label.set_text(f"Saved profiles: {len(profiles)} on page · offset {offset}")

    def can_discard() -> bool:
        if draft.dirty:
            ui.notify("Unsaved changes. Save or click Discard Edits before switching.",
                      color="warning")
            return False
        return True

    def load_profile() -> None:
        require_read()
        nonlocal draft, selected_step
        if not can_discard() or not profile_select.value:
            return
        try:
            draft = service.open(str(profile_select.value))
            selected_step = 0
            populate()
            ui.notify("Loaded latest persisted revision", color="positive")
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    def new_profile() -> None:
        require_edit()
        nonlocal draft, selected_step
        if not can_discard():
            return
        draft = service.new_draft()
        selected_step = 0
        populate()

    def discard() -> None:
        require_edit()
        nonlocal draft, selected_step
        try:
            draft = (service.open(draft.profile_id) if draft.profile_id
                     else service.new_draft())
            selected_step = 0
            populate()
            ui.notify("Unsaved edits discarded", color="info")
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    def meta(field: str, value: object) -> None:
        nonlocal draft
        # NiceGUI emits on_change during server-side display synchronization;
        # identical values are not mutation requests.
        if value == getattr(draft.profile, field, object()):
            return
        try:
            require_edit()
        except (AuthenticationError, AuthorizationError):
            # Permission denial is already durably audited by G08.
            return
        try:
            draft = service.set_metadata(draft, field, value)
            status_label.set_text("UNSAVED CHANGES · Save to create an immutable revision")
        except ValueError as exc:
            notice_error(exc)

    def grid_select(event) -> None:
        require_read()
        nonlocal selected_step
        data = event.args.get("data", {}) if isinstance(event.args, dict) else {}
        number = data.get("step") if isinstance(data, dict) else None
        if type(number) is int and 1 <= number <= len(draft.profile.steps):
            selected_step = number - 1

    def grid_edit(event) -> None:
        require_edit()
        nonlocal draft, selected_step
        args = event.args if isinstance(event.args, dict) else {}
        data = args.get("data", {})
        number = data.get("step") if isinstance(data, dict) else None
        field = args.get("colId")
        try:
            if type(number) is not int or field not in columns_fields:
                raise ValueError("Invalid grid edit")
            selected_step = number - 1
            draft = service.edit_step(draft, selected_step, field, args.get("newValue"))
        except (ValueError, TypeError) as exc:
            notice_error(exc)
        finally:
            # Server canonical state always replaces untrusted client cell value.
            populate()

    def change_step(operation: str) -> None:
        require_edit()
        nonlocal draft
        try:
            draft = service.change_step(draft, operation,
                                        None if operation == "add" else selected_step)
            populate()
        except ValueError as exc:
            notice_error(exc)

    def save() -> None:
        require_edit()
        nonlocal draft
        if service.is_library_template(draft):
            open_save_as()  # a library template becomes yours only under a new name
            return
        try:
            draft = service.save(draft)
            populate()
            refresh_library()
            profile_select.value = draft.profile_id
            ui.notify("Saved immutable revision " + str(draft.viewed_revision), color="positive")
        except ProfileConflictError:
            conflict_label.set_text(
                "CONFLICT: another browser saved a newer revision. Your draft is preserved. "
                "Export/copy your changes externally or explicitly discard and reload latest; "
                "this editor will not overwrite the new head."
            )
            ui.notify("Stale revision: changes NOT saved", color="negative", timeout=9000)
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    def open_save_as() -> None:
        require_edit()
        library = service.is_library_template(draft)
        save_as_name.value = "" if library else (draft.profile.name[:153] + " (Copy)")[:160]
        save_as_note.set_text(
            "This library template is loaded into the editor. Saving it under your own "
            "name creates a regular profile you can edit and run; the library template "
            "itself never runs. Temperature steps only — not a qualified standard test."
            if library else
            "Saves the steps shown in the editor as a new profile with its own history.")
        save_as_dialog.open()

    def save_as() -> None:
        require_edit()
        nonlocal draft
        try:
            draft = service.save_as(draft, save_as_name.value)
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)
            return
        save_as_dialog.close()
        populate()
        refresh_library()
        profile_select.value = draft.profile_id
        ui.notify(f"Saved as new profile “{draft.profile.name}” (revision 1)",
                  color="positive")

    def duplicate() -> None:
        require_edit()
        nonlocal draft
        try:
            draft = service.duplicate(draft)
            populate()
            refresh_library()
            profile_select.value = draft.profile_id
            ui.notify("Saved a distinct profile identity", color="positive")
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    def browse_revision() -> None:
        require_read()
        nonlocal draft
        if not can_discard() or not draft.profile_id:
            return
        raw = version_input.value
        try:
            if type(raw) is bool or raw is None or int(raw) != raw:
                raise ValueError("Revision must be a whole number")
            draft = service.open(draft.profile_id, int(raw))
            populate()
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    def restore() -> None:
        require_edit()
        nonlocal draft
        try:
            draft = service.use_historical_as_draft(draft)
            populate()
            ui.notify("Historical copy ready to save as a NEW revision", color="warning")
        except ValueError as exc:
            notice_error(exc)

    def export_file(format: str) -> None:
        require_read()
        try:
            data, filename, content_type = service.export(draft, format=format)
            ui.download.content(data, filename, media_type=content_type)
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    async def import_file(event) -> None:
        require_edit()
        nonlocal draft, selected_step
        if not can_discard():
            return
        try:
            data = await event.file.read()
            filename = event.file.name
            require_edit()  # Revalidate after await: session may be revoked mid-upload.
            draft = service.import_file(
                data, filename=filename, legacy_reach_timeout_s=legacy_timeout.value
            )
            selected_step = 0
            populate()
            refresh_library()
            profile_select.value = draft.profile_id
            import_dialog.close()
            ui.notify("Imported and saved revision 1", color="positive")
        except DuplicateProfileError as exc:
            ui.notify("Duplicate skipped: " + exc.header.profile_id, color="warning")
        except (ValueError, TypeError, UnicodeError, OSError) as exc:
            notice_error(exc)

    # Built-in method catalogue: read-only until an operator explicitly
    # requests one of the few schema-representable research candidates.
    standards = standard_templates()
    methods = {item.id: item for item in method_templates()}

    def select_standard() -> None:
        require_read()
        record = next((s for s in standards if s.id == standard_select.value), None)
        method_select.options = (
            {item_id: f"{item_id} · {methods[item_id].method}"
             for item_id in record.method_ids} if record else {}
        )
        method_select.value = None
        method_select.update()
        standard_detail.set_text(
            f"{record.standard}: {record.test_family}. "
            f"Extraction: {record.extraction_state}. "
            f"Source: {record.source_url}. {record.comment}"
            if record else "Choose a standard to inspect extracted test methods.")
        select_method()

    def _reported_caps():
        # No physical I/O. This is an application-reported capability envelope,
        # NOT a certification of the real Vötsch chamber.
        try:
            from chamber_web.main import get_dashboard_service
            return get_dashboard_service(service.chamber_id).view().capabilities
        except (RuntimeError, AttributeError, ValueError, OSError):
            return None

    def check_partial_coverage() -> None:
        require_read()
        method_id = method_select.value
        if method_id not in PARTIAL_METHOD_IDS:
            coverage_label.set_text(
                "Only eligible multi-step temperature methods can be assessed; "
                "humidity, shock and REESS safety are excluded.")
            make_candidate_button.disable()
            return
        try:
            report = assess_partial_coverage(
                str(method_id), _reported_caps(),
                tmin_c=partial_min.value,
                tmax_c=partial_max.value,
            )
            coverage_label.set_text(
                f"{report.percentage}% of temperature setpoints supported "
                f"({report.supported_points}/{report.possible_points}). "
                f"{'(partially) candidate eligible for review.' if report.meets_threshold else 'Below 85%: draft blocked.'} "
                + report.comment)
            if report.meets_threshold and can_mutate:
                make_candidate_button.enable()
            else:
                make_candidate_button.disable()
        except (ValueError, TypeError) as exc:
            coverage_label.set_text(
                "Partial coverage not established: " + str(exc))
            make_candidate_button.disable()

    def select_method() -> None:
        require_read()
        candidate = methods.get(method_select.value)
        make_candidate_button.disable()  # Never carry eligibility across selections.
        if candidate is None:
            method_detail.set_text(
                "No extracted method selected. Some OEM standards need controlled "
                "documents before any numeric profile can be defined.")
            coverage_label.set_text("")
            return
        partial = candidate.id in PARTIAL_METHOD_IDS
        if candidate.can_make_draft or partial:
            # Editable starting values so a template loads in one click; every
            # value then appears in the editor grid for review before saving.
            start = _LIBRARY_STARTING_VALUES.get(candidate.id, {})
            template_target.value = start.get("target")
            template_duration.value = start.get("dwell")
            partial_min.value = start.get("tmin")
            partial_max.value = start.get("tmax")
            template_tolerance.value = template_tolerance.value or 2
            template_stabilization.value = template_stabilization.value or 300
            template_reach.value = template_reach.value or 7200
        method_detail.set_text(
            f"{candidate.standard} {candidate.method} · {candidate.temperatures} · "
            f"{candidate.sequence} · DUT: {candidate.dut_state}. "
            f"Evidence: {candidate.evidence}. Missing: {candidate.missing}. "
            f"Required equipment: {candidate.equipment}. "
            f"Source: {candidate.source_url}. "
            + ("Candidate draft available with explicit engineering parameters. "
               if candidate.can_make_draft else
               "(partially) candidate: check >=85% of reported temperature setpoints. "
               if partial else
               "RESEARCH ONLY: unsupported/incomplete for temperature-only editor. ")
            + "No automatic qualification or chamber execution.")
        if candidate.can_make_draft and can_mutate:
            make_candidate_button.enable()
            coverage_label.set_text("Template ready — Load into editor to see and change every step.")
        elif partial:
            check_partial_coverage()
        else:
            coverage_label.set_text(
                "Temperature-setpoint coverage cannot establish test compliance: "
                "this method needs unsupported facilities, DUT operations, "
                "controlled OEM requirements or timing.")

    def make_template_draft() -> None:
        require_edit()
        nonlocal draft, selected_step
        if not can_discard():
            return
        try:
            method = methods.get(method_select.value)
            if method is None:
                raise ValueError("Select an extracted method first")
            if method.can_make_draft:
                draft = candidate_draft(
                    method.id,
                    target_c=template_target.value,
                    dwell_s=template_duration.value,
                    tolerance_c=template_tolerance.value,
                    stabilize_s=template_stabilization.value,
                    reach_timeout_s=template_reach.value,
                )
            elif method.id in PARTIAL_METHOD_IDS:
                # Fail closed on current reported limits and all missing inputs.
                draft = partial_candidate_draft(
                    method.id, _reported_caps(),
                    tmin_c=partial_min.value,
                    tmax_c=partial_max.value,
                    dwell_s=template_duration.value,
                    tolerance_c=template_tolerance.value,
                    stabilize_s=template_stabilization.value,
                    reach_timeout_s=template_reach.value,
                )
            else:
                raise ValueError("This method is research-only; no draft generator")
            selected_step = 0
            populate()
            ui.notify("Library template loaded into the editor. Review every step, "
                      "change what you need, then Save as new profile to run it.",
                      color="info", timeout=7000)
            ui.run_javascript("document.getElementById('profile-editor')"
                              "?.scrollIntoView({behavior:'smooth',block:'start'})")
        except (ValueError, TypeError) as exc:
            notice_error(exc)

    def paginate(delta: int) -> None:
        require_read()
        nonlocal offset
        offset = max(0, offset + 100 * delta)
        refresh_library()

    def render_run(view: RunView) -> None:
        from chamber_web.main import profile_execution_lab
        mode = profile_execution_lab(service.chamber_id)
        mode_name = ("supervised operational" if mode is not None and
                     mode.independent_watchdog else "isolated lab")
        stop_confirm_button.set_visibility(view.supervised)
        stop_confirm_label.set_visibility(view.supervised)
        stop_confirm_label.set_text(
            "STOP procedure confirmed for this shift" if view.stop_procedure_confirmed
            else "Before a physical run: confirm you can perform the chamber's own "
                 "STOP and emergency stop. Web STOP is not an emergency stop.")
        if view.admin_override:
            run_mode_label.set_text(
                f"ADMIN TAKEOVER · {mode_name} · manual lease may be reassigned "
                f"only after verified STOPPED · controller {view.controller_state}")
        elif view.lab:
            run_mode_label.set_text(
                f"Physical chamber · {mode_name} mode · controller {view.controller_state}" +
                (" · Run Loaded Revision re-verifies STOPPED and clears the "
                 "restart lock"
                 if view.stop_latched and view.controller_state == "UNKNOWN" else ""))
        elif not view.simulation:
            run_mode_label.set_text(
                "Physical HIL: signed site permit, live supervision and an explicit "
                "STOP-procedure confirmation required"
                if view.supervised else
                "Profile execution disabled: enable isolated lab mode in Settings "
                "or configure a supervised H02 permit in the server environment")
        elif view.stop_latched and view.controller_state == "VERIFIED_STOPPED":
            run_mode_label.set_text(
                "Verified STOP · next Run Profile rechecks and rearms safely")
        elif view.stop_latched:
            run_mode_label.set_text(
                "Unverified STOP / fault · Admin reconciliation required")
        else:
            run_mode_label.set_text(f"Simulation · controller {view.controller_state}")
        if view.state is None:
            run_state_label.set_text("No profile run since server start")
            run_detail_label.set_text("")
        else:
            elapsed = ("" if view.elapsed_s is None else
                       f" · elapsed {int(view.elapsed_s // 60)}:{int(view.elapsed_s % 60):02d}")
            run_state_label.set_text(
                f"{view.state} · {view.profile_name} rev {view.revision} · "
                f"step {view.step}/{view.total_steps}" +
                ("" if view.target_c is None else f" · target {view.target_c:g} °C") +
                elapsed
            )
            run_detail_label.set_text(
                f"Operator {view.operator} · run {view.run_id}" +
                (f" · {view.reason}" if view.reason else "")
            )
        for button, allowed in ((run_button, view.can_start), (stop_run_button, view.can_stop),
                                (pause_button, view.can_pause),
                                (resume_button, view.can_resume)):
            if allowed:
                button.enable()
            else:
                button.disable()
        run_events.rows = [
            {"sequence": e.sequence, "kind": e.kind, "state": e.state, "step": e.step,
             "detail": e.detail,
             "temperature": "" if e.temperature_c is None else f"{e.temperature_c:.2f}"}
            for e in reversed(view.events)
        ]
        run_events.update()
        run_events.set_visibility(bool(view.events))

    def refresh_run() -> None:
        session, _ = active_tokens()
        try:
            view = execution.view(session)
        except (AuthenticationError, AuthorizationError):
            run_timer.deactivate()
            ui.navigate.to("/login")
            return
        render_run(view)

    async def run_action(name: str, call) -> None:
        session, csrf = active_tokens()
        try:
            await call(session, csrf)
            ui.notify(name, color="positive")
        except _RUN_ERRORS as exc:
            notice_error(exc)
        refresh_run()

    async def start_run() -> None:
        if draft.profile_id is None or draft.dirty or not draft.viewed_revision:
            ui.notify("Load a saved revision without unsaved edits to run it",
                      color="warning")
            return
        profile_id, revision = draft.profile_id, draft.viewed_revision
        from chamber_web.main import profile_execution_is_simulation, profile_execution_lab
        success_message = (
            f"Started revision {revision} in simulation"
            if profile_execution_is_simulation(service.chamber_id) else
            f"Started revision {revision} on the physical chamber "
            f"({'supervised operational' if profile_execution_lab(service.chamber_id).independent_watchdog else 'isolated lab'} mode)"
            if profile_execution_lab(service.chamber_id) is not None else
            f"Started revision {revision} under supervised H02 permit"
        )
        await run_action(
            success_message,
            lambda session, csrf: execution.start_async(session, csrf, profile_id, revision),
        )

    def threaded(method):
        return lambda session, csrf: asyncio.to_thread(method, session, csrf)

    # Dynamic imports are not used: everything needed for Windows/offline
    # packaging is in the installed NiceGUI/Python dependency closure.
    columns_fields = {column["field"] for column in columns if column["field"] != "step"}
    with ui.dialog() as save_as_dialog, ui.card().classes("w-full").style("max-width:480px"):
        ui.label("Save as new profile").classes("panel-heading")
        save_as_note = ui.label("").classes("text-sm text-grey-8")
        save_as_name = ui.input("New profile name").props(
            "outlined dense autofocus maxlength=160").classes("w-full")
        with ui.row().classes("gap-2 justify-end w-full"):
            ui.button("Cancel", on_click=save_as_dialog.close).props("flat no-caps")
            ui.button("Save as new profile", icon="save", on_click=save_as).props(
                "unelevated no-caps").mark("save-as-confirm")
    with ui.dialog() as import_dialog:
        with ui.card().classes("w-full").style("max-width:520px"):
            ui.label("Import canonical CSV / ZIP or legacy six-column CSV").classes(
                "panel-heading")
            ui.label("Legacy CSV needs an explicit reach timeout. Its demo ramp is NOT a "
                     "physical gradient. ZIP keeps legacy originals and provenance.").classes(
                         "text-sm text-orange-9")
            legacy_timeout = ui.number("Legacy reach timeout (seconds)",
                                       min=1, max=2592000).props("outlined")
            ui.upload(on_upload=import_file, auto_upload=True,
                      max_file_size=2 * MAX_BYTES).props("accept=.csv,.zip").classes("w-full")
            ui.button("Close", on_click=import_dialog.close).props("flat")
    from chamber_web.main import get_dashboard_service
    from chamber_web.ui_pages import page_frame
    from chamber_web.main import profile_execution_is_simulation, profile_execution_lab
    lab = profile_execution_lab(service.chamber_id)
    if profile_execution_is_simulation(service.chamber_id):
        mode_text = "SIMULATION · Saved revisions run only against the simulated chamber"
    elif lab is not None and lab.independent_watchdog:
        mode_text = ("PHYSICAL CHAMBER · supervised operational mode · "
                     "independent watchdog required for all profile runs")
    elif lab is not None:
        mode_text = ("PHYSICAL CHAMBER · isolated lab mode · saved revisions drive the "
                     "real chamber")
    else:
        mode_text = ("PHYSICAL CHAMBER · profile runs disabled — enable isolated lab mode "
                     "in Settings or configure a supervised H02 permit in the environment")

    def panel_title(icon: str, text: str):
        with ui.row().classes("items-center gap-2 no-wrap"):
            ui.icon(icon).classes("pf-title-icon")
            ui.label(text).classes("panel-heading")

    with page_frame("/profiles", get_dashboard_service(service.chamber_id), title="Profiles"):
        with ui.row().classes("pf-intro items-center no-wrap w-full"):
            ui.label("Persistent Profiles / Revisions").classes("pf-page-title")
            ui.label(mode_text).classes(
                "pf-mode " + ("sim" if profile_execution_is_simulation(service.chamber_id)
                              else "hw"))
            ui.label("Profiles are saved on the server. Editing never starts or controls "
                     "the physical chamber.").classes("pf-intro-note")
        with ui.element("div").classes("pf-layout"):
            # ---------------- main column: edit, preview, run ----------------
            with ui.column().classes("pf-main gap-3"):
                with ui.column().classes("panel gap-2"):
                    with ui.row().classes("panel-head"):
                        panel_title("edit_note", "Profile Editor")
                        with ui.row().classes("gap-2"):
                            duplicate_button = ui.button(
                                "Duplicate Profile", icon="content_copy",
                                on_click=duplicate).props("outline no-caps dense")
                            save_as_button = ui.button(
                                "Save as new…", icon="drive_file_rename_outline",
                                on_click=open_save_as).props("outline no-caps dense")
                            save_button = ui.button("Save Revision", icon="save",
                                                    on_click=save).props(
                                                        "unelevated no-caps dense")
                    status_label = ui.label("").classes("pf-status")
                    conflict_label = ui.label("").classes("text-sm text-negative")
                    with ui.row().classes("items-start gap-2 w-full no-wrap"):
                        name_input = ui.input(
                            "Profile name",
                            on_change=lambda e: meta("name", e.value)).props(
                                "outlined dense").classes("flex-grow")
                        repeat_input = ui.number(
                            "Repeats", min=1, max=100, step=1,
                            on_change=lambda e: meta("repeat_count", e.value)).props(
                                "outlined dense").style("width:110px")
                    description_input = ui.textarea(
                        "Profile description",
                        on_change=lambda e: meta("description", e.value)
                    ).props("outlined dense autogrow rows=1").classes("w-full")
                    # Preview: what the chamber temperature will roughly do.
                    with ui.row().classes("pf-preview-head items-center w-full"):
                        ui.label("Temperature preview").classes("section-title")
                        preview_summary = ui.label("").classes("pf-preview-summary")
                    preview_chart = ui.echart({
                        "animation": False,
                        "grid": {"left": 46, "right": 14, "top": 12, "bottom": 30},
                        "tooltip": {"trigger": "axis"},
                        "xAxis": {"type": "value", "name": "min", "nameGap": 4,
                                  "axisLabel": {"fontSize": 10}},
                        "yAxis": {"type": "value", "name": "°C", "scale": True,
                                  "axisLabel": {"fontSize": 10},
                                  "splitLine": {"lineStyle": {"color": "#e8edf2"}}},
                        "series": [{"name": "Target", "type": "line", "symbol": "circle",
                                    "symbolSize": 5, "data": [],
                                    "lineStyle": {"width": 2, "color": "#2379c6"},
                                    "areaStyle": {"color": "#2379c61a"}}],
                    }).classes("pf-preview")
                    # Steps: toolbar above the grid, help text next to it.
                    with ui.row().classes("pf-steps-head items-center w-full"):
                        ui.label("Steps").classes("section-title")
                        with ui.row().classes("gap-1 flex-wrap"):
                            mutation_buttons = [
                                ui.button("Add Step", icon="add",
                                          on_click=lambda: change_step("add")),
                                ui.button("Duplicate Step", icon="content_copy",
                                          on_click=lambda: change_step("duplicate")),
                                ui.button("Move Up", icon="arrow_upward",
                                          on_click=lambda: change_step("up")),
                                ui.button("Move Down", icon="arrow_downward",
                                          on_click=lambda: change_step("down")),
                                ui.button("Delete Step", icon="delete_outline",
                                          on_click=lambda: change_step("delete")),
                            ]
                            for button in mutation_buttons:
                                button.props("flat dense no-caps size=sm").classes(
                                    "pf-step-button")
                            mutation_buttons.append(save_button)
                    grid = ui.aggrid({
                        "columnDefs": columns,
                        "rowData": [],
                        "defaultColDef": {"resizable": True, "sortable": False},
                        "singleClickEdit": True,
                        "stopEditingWhenCellsLoseFocus": True,
                        "rowSelection": "single",
                    }).classes("w-full pf-grid").style("height:160px")
                    grid.on("cellClicked", grid_select)
                    grid.on("cellValueChanged", grid_edit)
                    ui.label("Choose a row, then edit grid cells or reorder with the buttons. "
                             "Outputs use ON / OFF / UNCHANGED; other outputs use, for "
                             "example, 2=ON;3=OFF. Gradients may be blank (null).").classes(
                                 "pf-hint")
                    provenance_label = ui.label("").classes("pf-hint")
                    compatibility_label = ui.label("").classes("pf-warn")

                with ui.column().classes("panel gap-2"):
                    with ui.row().classes("panel-head"):
                        panel_title("play_circle_outline", "Profile Run")
                        with ui.row().classes("gap-1"):
                            run_button = ui.button("Run Loaded Revision", icon="play_arrow",
                                                   on_click=start_run).props(
                                                       "unelevated no-caps dense")
                            pause_button = ui.button(
                                "Pause", icon="pause",
                                on_click=lambda: run_action(
                                    "Run paused", threaded(execution.pause)),
                            ).props("outline no-caps dense")
                            resume_button = ui.button(
                                "Resume", icon="play_circle",
                                on_click=lambda: run_action(
                                    "Run resumed", threaded(execution.resume)),
                            ).props("outline no-caps dense")
                            stop_run_button = ui.button(
                                "Stop Run", icon="stop",
                                on_click=lambda: run_action(
                                    "STOP requested", threaded(execution.cancel)),
                            ).props("unelevated no-caps dense color=negative")
                    with ui.column().classes("pf-run-state gap-0 w-full"):
                        run_state_label = ui.label("").classes("pf-run-main")
                        run_detail_label = ui.label("").classes("pf-hint")
                        run_mode_label = ui.label("").classes("pf-warn")
                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        stop_confirm_button = ui.button(
                            "Confirm STOP Procedure", icon="health_and_safety",
                            on_click=lambda: run_action(
                                "Physical STOP procedure confirmed",
                                threaded(execution.confirm_physical_stop_procedure)),
                        ).props("outline no-caps dense")
                        stop_confirm_label = ui.label("").classes("pf-hint")
                    stop_confirm_button.set_visibility(False)
                    stop_confirm_label.set_visibility(False)
                    run_events = ui.table(
                        columns=[{"name": key, "label": label, "field": key, "align": "left"}
                                 for key, label in (("sequence", "#"), ("kind", "Event"),
                                                    ("state", "State"), ("step", "Step"),
                                                    ("temperature", "°C"),
                                                    ("detail", "Detail"))],
                        rows=[], row_key="sequence",
                    ).props("dense flat hide-no-data").classes("w-full pf-events")
                    ui.label("The run belongs to the server: closing this page does not stop "
                             "it. Pause only suspends qualification; the chamber keeps its "
                             "setpoint. Stop Run ends the run with a verified STOP. Web STOP "
                             "is not an emergency stop.").classes("pf-hint")

            # ---------------- side column: library, history, files ----------------
            with ui.column().classes("pf-side gap-3"):
                with ui.column().classes("panel gap-2"):
                    panel_title("folder_open", "Profile Library")
                    profile_select = ui.select({}, label="Saved profiles",
                                               with_input=True).props(
                                                   "outlined dense").classes("w-full")
                    with ui.row().classes("gap-1 w-full no-wrap"):
                        ui.button("Load", icon="folder_open", on_click=load_profile).props(
                            "unelevated no-caps dense").classes("flex-grow").mark(
                                "load-profile")
                        new_button = ui.button("New", icon="add", on_click=new_profile).props(
                            "outline no-caps dense").classes("flex-grow")
                        discard_button = ui.button("Discard Edits", icon="undo",
                                                   on_click=discard).props(
                                                       "outline no-caps dense").classes(
                                                           "flex-grow")
                    with ui.row().classes("items-center gap-1 w-full no-wrap"):
                        ui.button("Previous 100", on_click=lambda: paginate(-1)).props(
                            "flat dense no-caps size=sm")
                        ui.button("Next 100", on_click=lambda: paginate(1)).props(
                            "flat dense no-caps size=sm")
                        count_label = ui.label("").classes("pf-hint")

                with ui.column().classes("panel gap-2"):
                    panel_title("history", "Immutable Revision History")
                    with ui.row().classes("items-center gap-1 w-full no-wrap"):
                        version_input = ui.number("Revision #", min=1, step=1,
                                                  value=1).props("outlined dense").style(
                                                      "width:100px")
                        ui.button("View Revision", on_click=browse_revision).props(
                            "outline dense no-caps")
                    ui.button("Restore Historical as Draft", icon="restore",
                              on_click=restore).props("flat dense no-caps")
                    ui.label("Historical revisions cannot be edited or replaced. Restoring "
                             "creates a new head only after Save and optimistic revision "
                             "check.").classes("pf-hint")

                with ui.column().classes("panel gap-2"):
                    panel_title("import_export", "Import / Export")
                    import_button = ui.button("Import CSV / ZIP", icon="upload",
                                              on_click=import_dialog.open).props(
                                                  "outline no-caps dense").classes("w-full")
                    with ui.element("div").classes("pf-export-grid"):
                        ui.button("Download ZIP (lossless)", icon="archive",
                                  on_click=lambda: export_file("zip")).props(
                                      "flat dense no-caps")
                        ui.button("Canonical CSV", icon="download",
                                  on_click=lambda: export_file("csv")).props(
                                      "flat dense no-caps")
                        ui.button("Spreadsheet-safe CSV", icon="table_view",
                                  on_click=lambda: export_file("spreadsheet_csv")).props(
                                      "flat dense no-caps")
                    ui.label("CSV loses legacy original and legacy ramp provenance. "
                             "Spreadsheet-safe CSV escapes formula-like notes and is not "
                             "byte-identical to machine CSV. ZIP is archival.").classes(
                                 "pf-hint")

                with ui.column().classes("panel gap-2"):
                    with ui.expansion().classes("pf-standards w-full").props(
                            "dense header-class=pf-standards-head") as standards_panel:
                        with standards_panel.add_slot("header"):
                            with ui.row().classes("items-center gap-2 no-wrap"):
                                ui.icon("science").classes("pf-title-icon")
                                ui.label("Automotive Temperature Standards Library").classes(
                                    "panel-heading")
                        with ui.column().classes("gap-2 w-full"):
                            ui.label(
                                "86 researched standards · 60 extracted method variants. "
                                "Pick a method and load it into the editor to see every "
                                "step. Save it under your own name to get a regular profile "
                                "you can change and run. Library templates themselves never "
                                "run, and a saved profile is temperature steps only — not a "
                                "qualified standard test."
                            ).classes("pf-warn")
                            standard_select = ui.select(
                                {item.id: f"{item.standard} · {item.id}" for item in standards},
                                label="Select standard / OEM", with_input=True,
                                on_change=lambda _: select_standard(),
                            ).props("outlined dense").classes("w-full")
                            standard_detail = ui.label(
                                "Choose a standard to inspect extracted test methods."
                            ).classes("pf-hint")
                            method_select = ui.select(
                                {}, label="Select method / temperature profile",
                                with_input=True, on_change=lambda _: select_method(),
                            ).props("outlined dense").classes("w-full")
                            method_detail = ui.label("No extracted method selected.").classes(
                                "pf-warn")
                            coverage_label = ui.label(
                                "Chamber-reported limits are not a physical qualification. "
                                "85% refers to temperature setpoints only, not test compliance."
                            ).classes("pf-warn")
                            with ui.element("div").classes("pf-form-grid"):
                                partial_min = ui.number(
                                    "ISO step Tmin °C (partial assessment)"
                                ).props("outlined dense")
                                partial_max = ui.number(
                                    "ISO step Tmax °C (partial assessment)"
                                ).props("outlined dense")
                            ui.button(
                                "Check partial (≥85%)", icon="fact_check",
                                on_click=check_partial_coverage,
                            ).props("outline dense no-caps")
                            with ui.element("div").classes("pf-form-grid"):
                                template_target = ui.number(
                                    "Tmin / Tmax / severity °C (only if not fixed)"
                                ).props("outlined dense")
                                template_duration = ui.number(
                                    "Dwell seconds (required for partial / IEC)", min=1
                                ).props("outlined dense")
                                template_tolerance = ui.number(
                                    "DUT tolerance °C (required)", min=0.001
                                ).props("outlined dense")
                                template_stabilization = ui.number(
                                    "DUT stabilization seconds (required)", min=1
                                ).props("outlined dense")
                                template_reach = ui.number(
                                    "Reach watchdog seconds (required)", min=1
                                ).props("outlined dense")
                            make_candidate_button = ui.button(
                                "Load into editor",
                                icon="open_in_new", on_click=make_template_draft,
                            ).props("unelevated dense no-caps")
                            make_candidate_button.disable()
                            ui.label(
                                "PARTIALLY means >=85% of extracted temperature setpoint "
                                "occurrences inside the application-reported envelope, NOT "
                                "85% of a standard. Missing setpoints are omitted and "
                                "recorded, not substituted. No DUT supply switching, "
                                "controlled ramps, thermal shock or humidity. A complete OEM "
                                "clause and physical facility qualification remain mandatory."
                            ).classes("pf-hint")
    if not can_mutate:
        for button in (new_button, discard_button, duplicate_button, import_button,
                       save_as_button):
            button.disable()
    refresh_library()
    populate()
    run_timer = ui.timer(1.0, refresh_run)
    refresh_run()
