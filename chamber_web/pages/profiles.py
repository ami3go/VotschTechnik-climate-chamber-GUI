"""G03-C NiceGUI profile editor; persistent data belongs only to ProfileStore.

Only profile metadata/step drafts live in page closures. Saved revisions may
be run only in simulation through the server-owned ProfileExecutionService;
there are no browser-local authoritative copies or automatic profile starts.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from nicegui import ui

from chamber_web.icons import lucide_icon

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.persistence.data_paths import folder_database_path, profile_database_path
from chamber_web.security.auth import AuthenticationError, AuthorizationError, Role
from chamber_web.security.guards import Permission
from chamber_web.security.nicegui import (active_tokens, current_actor, get_security,
                                          require_authenticated_page,
                                          require_browser_permission)
from chamber_web.domain.profile import MAX_BYTES, format_digital_outputs
from chamber_web.persistence.profile_folders import ProfileFolderStore
from chamber_web.persistence.profiles import (
    ProfileConflictError, ProfileNotFoundError, ProfileStore,
)
from chamber_web.pages.profile_tree import (
    FOLDER_KINDS, LIB_LABEL, LIB_ROOT, AUTO_LABEL, add_search_keys, automotive_nodes,
    folder_choices,
    folder_node_id, index_nodes, library_nodes, node_path, profile_node_id,
)
from chamber_web.libraries.registry import default_library_registry
from chamber_web.services.profile_editor import (
    DuplicateProfileError, EditorDraft, ProfileEditorService,
    compatibility_warnings,
)
from chamber_web.services.profile_execution import ProfileExecutionService, RunView
from chamber_web.services.profile_runtime import ProfileRunRuntime, run_journal_directory


def default_database_path() -> Path:
    """Trusted process-owned storage, never a user/browser-selected pathname."""
    return profile_database_path()


@lru_cache(maxsize=4)
def _profile_store(path: str) -> ProfileStore:
    return ProfileStore(Path(path))


@lru_cache(maxsize=4)
def _folder_store(path: str) -> ProfileFolderStore:
    return ProfileFolderStore(folder_database_path(Path(path)))


@lru_cache(maxsize=64)
def _editor_for(chamber_id: str, path: str) -> ProfileEditorService:
    # Profiles are stored per chamber_id in one shared, server-owned database.
    return ProfileEditorService(_profile_store(path), chamber_id, _folder_store(path))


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
    _folder_store.cache_clear()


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


def _automotive_library():
    """The automotive standards library plugin, or None when it is unavailable."""
    return default_library_registry().library("automotive")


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


def _preview_step_spans(steps) -> list[tuple[float, float]]:
    """(start, end) minutes of each enabled step on the preview time axis."""
    spans: list[tuple[float, float]] = []
    t = 0.0
    previous: float | None = None
    for step in steps:
        if not step.enabled:
            continue
        start = t
        target = float(step.target_temperature_c)
        if previous is not None and target != previous:
            gradient = (step.ramp_up_c_per_min if target > previous
                        else step.ramp_down_c_per_min)
            if gradient is not None and float(gradient) > 0:
                t += abs(target - previous) / float(gradient)
        t += (float(step.stabilize_s) + float(step.dwell_s)) / 60.0
        spans.append((start, t))
        previous = target
    return spans


def run_marker_minutes(steps, step: int, step_elapsed_s: float | None) -> float | None:
    """Preview x position (minutes) of a running profile, or None.

    ``step`` is the 1-based scheduled step (enabled steps x repeats). The
    marker sits at the start of that step on the one-cycle preview plus the
    time already spent in it, capped at the step's end, because the preview
    does not model waiting to reach the target.
    """
    spans = _preview_step_spans(steps)
    if not spans or step < 1:
        return None
    start, end = spans[(step - 1) % len(spans)]
    spent = max(0.0, float(step_elapsed_s or 0.0)) / 60.0
    return round(start + min(spent, end - start), 2)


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



_TREE_HEADER = r'''
<div class="pf-node" :data-node="props.node.id" :title="props.node.label">
  <q-icon :name="props.node.icon" size="18px" aria-hidden="true" :class="'pf-node-icon ' + props.node.tone"/>
  <span class="pf-node-label">{{ props.node.label }}</span>
  <span v-if="props.node.badge" :class="'pf-badge ' + props.node.tone">{{ props.node.badge }}</span>
</div>
'''


@ui.page("/profiles")
def profiles_page() -> None:
    if not require_authenticated_page():
        return
    import importlib
    chamber_online = getattr(importlib.import_module("chamber_web.main"),
                             "chamber_online", None)
    if chamber_online is not None and not chamber_online():
        # No silent simulator: the Chambers page shows why it is offline.
        ui.navigate.to("/chambers")
        return
    try:
        service = get_profile_editor_service()
        execution = get_profile_execution_service()
    except ChamberSafetyError:
        ui.navigate.to("/chambers")  # nothing online: recover a chamber there
        return
    can_mutate = current_actor().role in (Role.ADMIN, Role.OPERATOR)

    def require_read() -> None:
        # Session, role, CSRF and revocation are rechecked at event dispatch.
        require_browser_permission(Permission.READ, service.chamber_id)

    def require_edit() -> None:
        require_browser_permission(Permission.PROFILE_EDIT, service.chamber_id)
    draft = service.new_draft()
    selected_step = 0
    columns = _grid_columns()
    # Explorer state (page-local view state only; folders are server-owned).
    selected_node: str | None = None
    template_node: str | None = None      # tree node of a loaded library template
    template_original: EditorDraft | None = None  # template as generated (for Discard)
    run_blockers: list[str] = []
    target_folder: str | None = None      # library folder new profiles are saved into
    current_method: str | None = None
    pending_action = None
    by_id: dict[str, dict] = {}
    parent_of: dict[str, str] = {}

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
        # Run gate shown before Run is pressed. Only definite mismatches against
        # the chamber's reported capabilities block here; the runner's start
        # preflight re-checks everything against live capabilities regardless.
        run_blockers[:] = list(warnings) if caps is not None else []
        if run_blockers:
            run_block_label.set_text(
                "This chamber cannot run the loaded profile: "
                + "; ".join(run_blockers[:4])
                + (f" (+{len(run_blockers) - 4} more)" if len(run_blockers) > 4 else "")
                + ". Change or disable those steps, then save."
                + (" To run at the chamber's own speed, clear the Ramp up / Ramp down "
                   "cells (or the transition times before loading)."
                   if any("gradient" in issue for issue in run_blockers) else ""))
        else:
            run_block_label.set_text("")

    def folder_path_labels(folder_id: str | None) -> list[str]:
        if folder_id is None:
            return [LIB_LABEL]
        node = folder_node_id(folder_id)
        return node_path(node, by_id, parent_of) if node in by_id else [LIB_LABEL]

    def update_breadcrumb() -> None:
        if draft.profile_id is not None and profile_node_id(draft.profile_id) in by_id:
            parts = node_path(profile_node_id(draft.profile_id), by_id, parent_of)
        elif service.is_library_template(draft) and template_node in by_id:
            parts = node_path(template_node, by_id, parent_of)
        elif draft.profile_id is not None:
            parts = [LIB_LABEL, draft.profile.name]
        else:
            parts = [*folder_path_labels(target_folder), "New profile (unsaved)"]
        breadcrumb.set_text(" › ".join(parts))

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
        history_label.set_text(
            "Save the profile first to build a revision history." if draft.profile_id is None
            else f"“{draft.profile.name}” · head revision {draft.expected_revision} · "
                 f"viewing {draft.viewed_revision}")
        update_breadcrumb()
        show_warnings()

    latest_run: dict = {"view": None}

    def update_run_marker() -> None:
        """Move the preview "Now" marker; driven every 10 s while a run is shown."""
        view = latest_run["view"]
        x = None
        if (view is not None and view.active and draft.profile_id is not None and
                view.profile_id == draft.profile_id and
                view.revision == draft.viewed_revision and not draft.dirty):
            x = run_marker_minutes(draft.profile.steps, view.step, view.step_elapsed_s)
        if x is None:
            data = []
        else:
            minutes = int((view.elapsed_s or 0) // 60)
            label = f"Now · step {view.step}/{view.total_steps} · {minutes} min"
            data = [{"name": label, "xAxis": x}]
        mark = preview_chart.options["series"][0]["markLine"]
        if mark["data"] != data:
            mark["data"] = data
            preview_chart.update()

    def update_preview() -> None:
        points, total_min = profile_preview_points(draft.profile.steps)
        preview_chart.options["series"][0]["data"] = points
        preview_chart.update()
        update_run_marker()
        enabled = sum(1 for step in draft.profile.steps if step.enabled)
        hours, minutes = divmod(int(round(total_min)), 60)
        repeats = draft.profile.repeat_count or 1
        preview_summary.set_text(
            f"{enabled} active step{'s' if enabled != 1 else ''} · "
            f"≈ {hours} h {minutes:02d} min per pass"
            + (f" · × {repeats} repeats" if repeats > 1 else "")
            + " · ramps from set gradients; reach waits not included")

    # ------------------------------ explorer tree ------------------------------
    # The standards library is a plugin; the page works without it.
    library = _automotive_library()
    standards = library.standards() if library is not None else ()
    extracted = library.methods() if library is not None else ()
    generic = library.generic_methods() if library is not None else ()
    methods = {item.id: item for item in (*extracted, *generic)}
    extracted_count = len(extracted)
    generic_by_standard = library.generic_methods_by_standard() if library is not None else {}
    generic_ids = {i for ids in generic_by_standard.values() for i in ids}
    partial_ids = library.partial_method_ids if library is not None else frozenset()
    standards_by_id = {item.id: item for item in standards}
    automotive_root = automotive_nodes(standards, methods, partial_ids, generic_by_standard)
    if library is None:
        automotive_root["label"] += " — unavailable (see Plugins)"

    def refresh_library() -> None:
        """Rebuild the tree from the server-owned store; keeps expansion/selection."""
        nonlocal by_id, parent_of, selected_node
        require_read()
        library_root = library_nodes(service.folders(), service.all_profiles(),
                                     service.placements())
        tree.props["nodes"] = add_search_keys([library_root, automotive_root])
        by_id, parent_of = index_nodes(tree.props["nodes"])
        if selected_node not in by_id:
            selected_node = None
            tree.deselect()
        tree.update()
        show_details()
        update_breadcrumb()

    def reveal(node_id: str) -> None:
        """Select a node programmatically (no handlers) and open its parents."""
        nonlocal selected_node, target_folder
        if node_id not in by_id:
            return
        ancestors, cursor = [], parent_of.get(node_id)
        while cursor is not None:
            ancestors.append(cursor)
            cursor = parent_of.get(cursor)
        tree.expand(ancestors)
        tree.select(node_id)
        selected_node = node_id
        tree.update()
        if selection_in_library():
            target_folder = folder_of_selection()
        show_details()

    def folder_of_selection() -> str | None:
        """Library folder implied by the tree selection (None = top level)."""
        node = by_id.get(selected_node or "")
        if node is None:
            return None
        if node["kind"] == "folder":
            return node["id"].split(":", 1)[1]
        if node["kind"] == "profile":
            return service.placements().get(node["id"].split(":", 1)[1])
        return None

    def selection_in_library() -> bool:
        node = by_id.get(selected_node or "")
        return node is not None and node["kind"] in ("lib-root", "folder", "profile")

    def tree_selected(event) -> None:
        nonlocal selected_node, target_folder
        require_read()
        if event.value is None:
            return
        selected_node = str(event.value)
        node = by_id.get(selected_node)
        if node is None:
            return
        if node["kind"] in FOLDER_KINDS:
            tree.expand([selected_node])  # one click opens a folder
            tree.update()
        if selection_in_library():
            target_folder = folder_of_selection()
            if draft.profile_id is None and not service.is_library_template(draft):
                update_breadcrumb()
        show_details()

    def tree_double_clicked(event) -> None:
        nonlocal selected_node
        require_read()
        node_id = event.args if isinstance(event.args, str) else None
        if node_id not in by_id:
            return
        if selected_node != node_id:
            reveal(node_id)
        if by_id[node_id]["kind"] in ("profile", "method"):
            load_selected()

    def show_details() -> None:
        nonlocal current_method
        node = by_id.get(selected_node or "")
        kind = node["kind"] if node else None
        profile_box.set_visibility(kind == "profile")
        template_box.set_visibility(kind == "method")
        folder_ops_enabled = can_mutate and kind in ("lib-root", "folder", "profile")
        for button, allowed in ((new_folder_button, folder_ops_enabled),
                                (rename_button, can_mutate and kind == "folder"),
                                (move_button, can_mutate and kind in ("folder", "profile")),
                                (delete_folder_button, can_mutate and kind == "folder")):
            button.enable() if allowed else button.disable()
        if node is None:
            details_title.set_text("Nothing selected")
            details_text.set_text(
                "Click a folder to open it; double-click a profile or a library method "
                "to load it into the editor. "
                f"{AUTO_LABEL}: {len(standards)} researched standards · "
                f"{extracted_count} extracted method variants · "
                f"{len(methods) - extracted_count} generic test-family profiles. "
                "Library templates themselves "
                "never run: save one under your own name to get a regular profile you can "
                "change and run — temperature steps only, not a qualified standard test.")
            return
        details_title.set_text(" › ".join(node_path(node["id"], by_id, parent_of)))
        if kind in ("lib-root", "folder"):
            count = len([c for c in node.get("children", ()) if c["kind"] == "profile"])
            subs = len([c for c in node.get("children", ()) if c["kind"] == "folder"])
            details_text.set_text(
                f"{subs} folder{'s' if subs != 1 else ''} · {count} profile"
                f"{'s' if count != 1 else ''} here. New profiles and Save as… copies are "
                "saved into the selected folder. Use the folder buttons above the tree to "
                "organise tests by OEM, project or campaign.")
        elif kind == "profile":
            profile_id = node["id"].split(":", 1)[1]
            details_text.set_text(f"Saved profile · {node['badge']} · ID {profile_id}. "
                                  "Double-click or Load into editor to see every step.")
        elif kind == "auto-root":
            details_text.set_text(
                f"{len(standards)} researched standards · {extracted_count} extracted method "
                f"variants · {len(methods) - extracted_count} generic test-family profiles "
                "(standards without a public numeric schedule: every value comes from the "
                "controlling document), grouped by category and standard. Pick one and load "
                "it into "
                "the editor to see every step. Save it under your own name to get a regular "
                "profile you can change and run. Library templates themselves never run, and "
                "a saved profile is temperature steps only — not a qualified standard test.")
        elif kind == "category":
            details_text.set_text(f"{node['badge']} standards in this category.")
        elif kind == "standard":
            record = standards_by_id.get(node["id"].split(":", 1)[1])
            details_text.set_text(
                f"{record.standard}: {record.test_family}. Extraction: "
                f"{record.extraction_state}. Source: {record.source_url}. {record.comment}"
                if record else "")
        elif kind == "method":
            method_id = node["id"].split(":")[-1]
            details_text.set_text("")
            if current_method != method_id:
                current_method = method_id
                select_method()

    def guard_discard(action, what: str) -> None:
        """Run ``action`` now, or after the operator confirms dropping unsaved edits."""
        nonlocal pending_action
        if not draft.dirty:
            action()
            return
        pending_action = action
        discard_question.set_text(
            f"The editor has unsaved changes to “{draft.profile.name}”. "
            f"Discard them and {what}?")
        discard_dialog.open()

    def confirm_discard() -> None:
        nonlocal pending_action
        action, pending_action = pending_action, None
        discard_dialog.close()
        if action is not None:
            action()

    def load_selected() -> None:
        require_read()
        node = by_id.get(selected_node or "")
        if node is None:
            return
        if node["kind"] == "profile":
            profile_id = node["id"].split(":", 1)[1]
            guard_discard(lambda: open_saved(profile_id), "load the selected profile")
        elif node["kind"] == "method":
            if not can_mutate:
                ui.notify("Viewers can inspect library methods but not load templates",
                          color="warning")
                return
            guard_discard(make_template_draft, "load the library template")

    def open_saved(profile_id: str) -> None:
        require_read()
        nonlocal draft, selected_step, template_node, target_folder
        try:
            draft = service.open(profile_id)
            selected_step = 0
            template_node = None
            target_folder = service.placements().get(profile_id)
            populate()
            ui.notify("Loaded latest persisted revision", color="positive")
        except (ValueError, ProfileNotFoundError) as exc:
            notice_error(exc)

    def can_discard() -> bool:
        if draft.dirty:
            ui.notify("Unsaved changes. Save or click Discard before switching.",
                      color="warning")
            return False
        return True

    def new_profile() -> None:
        require_edit()

        def start_new() -> None:
            nonlocal draft, selected_step, template_node, target_folder
            draft = service.new_draft()
            selected_step = 0
            template_node = None
            target_folder = folder_of_selection() if selection_in_library() else None
            populate()
        guard_discard(start_new, "start a new profile")

    def discard() -> None:
        require_edit()
        nonlocal draft, selected_step
        try:
            if draft.profile_id:
                draft = service.open(draft.profile_id)
            elif service.is_library_template(draft) and template_original is not None:
                draft = template_original
            else:
                draft = service.new_draft()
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

    def after_saved(message: str) -> None:
        nonlocal template_node, target_folder
        template_node = None
        target_folder = service.placements().get(draft.profile_id)
        refresh_library()
        reveal(profile_node_id(draft.profile_id))
        populate()
        ui.notify(message, color="positive")

    def save() -> None:
        require_edit()
        nonlocal draft
        if service.is_library_template(draft):
            open_save_as()  # a library template becomes yours only under a new name
            return
        try:
            draft = service.save(draft, folder_id=target_folder if draft.profile_id is None
                                 else None)
            after_saved("Saved immutable revision " + str(draft.viewed_revision))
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
        save_as_folder.options = folder_choices(service.folders())
        save_as_folder.value = target_folder if target_folder in save_as_folder.options else ""
        save_as_folder.update()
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
            draft = service.save_as(draft, save_as_name.value,
                                    folder_id=save_as_folder.value or None)
        except (ValueError, LookupError) as exc:
            notice_error(exc)
            return
        save_as_dialog.close()
        after_saved(f"Saved as new profile “{draft.profile.name}” (revision 1)")

    def duplicate() -> None:
        require_edit()
        nonlocal draft
        try:
            draft = service.duplicate(draft)
            after_saved("Saved a distinct profile identity")
        except (ValueError, LookupError) as exc:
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
        nonlocal draft, selected_step, template_node
        if not can_discard():
            return
        try:
            data = await event.file.read()
            filename = event.file.name
            require_edit()  # Revalidate after await: session may be revoked mid-upload.
            folder = folder_of_selection() if selection_in_library() else target_folder
            draft = service.import_file(
                data, filename=filename, legacy_reach_timeout_s=legacy_timeout.value,
                folder_id=folder,
            )
            selected_step = 0
            import_dialog.close()
            after_saved("Imported and saved revision 1")
        except DuplicateProfileError as exc:
            ui.notify("Duplicate skipped: " + exc.header.profile_id, color="warning")
        except (ValueError, TypeError, UnicodeError, OSError) as exc:
            notice_error(exc)

    # ------------------------------ folder actions ------------------------------
    folder_action = {"mode": None}

    def open_folder_dialog(mode: str) -> None:
        require_edit()
        node = by_id.get(selected_node or "")
        folder_action["mode"] = mode
        folder_dialog_input.set_visibility(mode in ("new", "rename"))
        folder_dialog_target.set_visibility(mode == "move")
        if mode == "new":
            parent = folder_of_selection() if selection_in_library() else None
            folder_action["parent"] = parent
            folder_dialog_title.set_text("New folder")
            folder_dialog_note.set_text("Create in: " + " › ".join(folder_path_labels(parent)))
            folder_dialog_input.value = ""
            folder_dialog_button.set_text("Create folder")
        elif mode == "rename" and node and node["kind"] == "folder":
            folder_dialog_title.set_text("Rename folder")
            folder_dialog_note.set_text(" › ".join(node_path(node["id"], by_id, parent_of)))
            folder_dialog_input.value = node["label"]
            folder_dialog_button.set_text("Rename")
        elif mode == "move" and node and node["kind"] in ("folder", "profile"):
            own = node["id"].split(":", 1)[1] if node["kind"] == "folder" else None
            folder_dialog_title.set_text("Move to folder")
            folder_dialog_note.set_text(f"Move “{node['label']}” to:")
            folder_dialog_target.options = folder_choices(service.folders(),
                                                          exclude_subtree_of=own)
            current = (parent_of.get(node["id"], LIB_ROOT))
            folder_dialog_target.value = (current.split(":", 1)[1]
                                          if current.startswith("folder:") else "")
            folder_dialog_target.update()
            folder_dialog_button.set_text("Move")
        elif mode == "delete" and node and node["kind"] == "folder":
            folder_dialog_title.set_text("Delete folder")
            folder_dialog_note.set_text(
                f"Delete the empty folder “{node['label']}”? Only empty folders can be "
                "deleted; profiles are never deleted from here.")
            folder_dialog_button.set_text("Delete folder")
        else:
            return
        folder_dialog.open()

    def apply_folder_action() -> None:
        require_edit()
        nonlocal target_folder
        mode = folder_action["mode"]
        node = by_id.get(selected_node or "")
        try:
            if mode == "new":
                folder = service.create_folder(folder_dialog_input.value,
                                               folder_action.get("parent"))
                message, focus = f"Folder “{folder.name}” created", folder_node_id(folder.folder_id)
            elif mode == "rename" and node:
                folder = service.rename_folder(node["id"].split(":", 1)[1],
                                               folder_dialog_input.value)
                message, focus = f"Folder renamed to “{folder.name}”", node["id"]
            elif mode == "move" and node:
                item_id = node["id"].split(":", 1)[1]
                target = folder_dialog_target.value or None
                if node["kind"] == "folder":
                    service.move_folder(item_id, target)
                else:
                    service.move_profile(item_id, target)
                    if draft.profile_id == item_id:
                        target_folder = target
                message, focus = f"Moved “{node['label']}”", node["id"]
            elif mode == "delete" and node:
                service.delete_folder(node["id"].split(":", 1)[1])
                message, focus = f"Folder “{node['label']}” deleted", parent_of.get(node["id"])
            else:
                return
        except (ValueError, LookupError) as exc:
            notice_error(exc)
            return
        folder_dialog.close()
        refresh_library()
        if focus:
            reveal(focus)
        update_breadcrumb()
        ui.notify(message, color="positive")

    # -------------------------- automotive library --------------------------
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
        method_id = current_method
        if method_id not in partial_ids:
            return
        try:
            report = library.assess_partial_coverage(
                str(method_id), _reported_caps(),
                tmin_c=partial_min.value,
                tmax_c=partial_max.value,
            )
            coverage_label.set_text(
                f"{report.percentage}% of temperature setpoints are inside this "
                f"chamber's reported limits ({report.supported_points}/"
                f"{report.possible_points}). Loading shows every setpoint; Run is "
                "refused while an enabled step is outside the limits. " + report.comment)
        except (ValueError, TypeError) as exc:
            coverage_label.set_text(
                "Chamber fit not assessed: " + str(exc) + ". Loading still shows every "
                "setpoint; Run checks the chamber before starting.")

    recipe_inputs: dict = {}

    def build_recipe_form(method_id: str | None) -> None:
        """One input per method parameter (Tmin, Tmax, holds, transitions, cycles)."""
        recipe_inputs.clear()
        recipe_grid.clear()
        recipe_title.set_visibility(method_id is not None)
        recipe_grid.set_visibility(method_id is not None)
        if method_id is None:
            return
        units = {"temp": "°C", "minutes": "min", "rate": "°C/min", "count": ""}
        with recipe_grid:
            for param in library.recipe_for(method_id).params:
                label = param.label + ("" if param.optional or param.default is not None
                                       else " *")
                widget = ui.number(
                    label, value=None if param.default is None else float(param.default),
                    step=1 if param.kind == "count" else None,
                ).props("outlined dense").mark("param-" + param.key)
                hint = param.hint or ("optional" if param.optional else "")
                if hint:
                    widget.props(f'hint="{hint}"')
                if units[param.kind]:
                    widget.props(f'suffix="{units[param.kind]}"')
                recipe_inputs[param.key] = widget

    def select_method() -> None:
        require_read()
        candidate = methods.get(current_method)
        make_candidate_button.disable()  # Never carry eligibility across selections.
        if candidate is None:
            method_detail.set_text(
                "No extracted method selected. Some OEM standards need controlled "
                "documents before any numeric profile can be defined.")
            coverage_label.set_text("")
            return
        partial = candidate.id in partial_ids
        parametric = not (candidate.can_make_draft or partial)
        partial_form.set_visibility(partial)
        template_target.set_visibility(not parametric)
        template_duration.set_visibility(not parametric)
        build_recipe_form(candidate.id if parametric else None)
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
        if can_mutate:
            make_candidate_button.enable()
        method_detail.set_text(
            f"{candidate.standard} {candidate.method} · {candidate.temperatures} · "
            f"{candidate.sequence} · DUT: {candidate.dut_state}. "
            f"Evidence: {candidate.evidence}. Missing: {candidate.missing}. "
            f"Required equipment: {candidate.equipment}. "
            f"Source: {candidate.source_url}. "
            + "No automatic qualification or chamber execution.")
        if candidate.can_make_draft:
            coverage_label.set_text("Template ready — Load into editor to see and change every step.")
        elif partial:
            check_partial_coverage()
        else:
            recipe = library.recipe_for(candidate.id)
            coverage_label.set_text(
                ("GENERIC test-family profile: this standard publishes no numeric schedule, "
                 "so every value is empty — take each one from the controlling document. "
                 if candidate.id in generic_ids else "")
                + "Set the method parameters below (values from the source are pre-filled; "
                "blank ones are required), then Load into editor. "
                + (("Not represented: " + recipe.not_represented) if recipe.not_represented
                   else ""))

    def make_template_draft() -> None:
        require_edit()
        nonlocal draft, selected_step, template_node, template_original
        try:
            method = methods.get(current_method)
            if method is None:
                raise ValueError("Select an extracted method first")
            if method.can_make_draft:
                new = library.candidate_draft(
                    method.id,
                    target_c=template_target.value,
                    dwell_s=template_duration.value,
                    tolerance_c=template_tolerance.value,
                    stabilize_s=template_stabilization.value,
                    reach_timeout_s=template_reach.value,
                )
            elif method.id in partial_ids:
                # Every setpoint is shown; Run refuses steps outside chamber limits.
                new = library.partial_candidate_draft(
                    method.id, _reported_caps(),
                    tmin_c=partial_min.value,
                    tmax_c=partial_max.value,
                    dwell_s=template_duration.value,
                    tolerance_c=template_tolerance.value,
                    stabilize_s=template_stabilization.value,
                    reach_timeout_s=template_reach.value,
                    keep_unsupported=True,
                )
            else:
                new = library.parametric_draft(
                    method.id,
                    {key: widget.value for key, widget in recipe_inputs.items()},
                    tolerance_c=template_tolerance.value,
                    stabilize_s=template_stabilization.value,
                    reach_timeout_s=template_reach.value,
                )
            # A freshly generated template is not an operator edit: loading another
            # test must not ask to discard it. Edits made afterwards mark it dirty.
            draft = template_original = replace(new, dirty=False)
            selected_step = 0
            template_node = selected_node
            populate()
            ui.notify("Library template loaded into the editor. Review every step, "
                      "change what you need, then Save as new profile to run it.",
                      color="info", timeout=7000)
        except (ValueError, TypeError) as exc:
            notice_error(exc)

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
        for button, allowed in ((run_button, view.can_start and not run_blockers),
                                (stop_run_button, view.can_stop),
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
        previous = latest_run["view"]
        latest_run["view"] = view
        render_run(view)
        # Show/hide at once when a run starts or ends; otherwise the 10 s timer moves it.
        if previous is None or previous.active != view.active or previous.run_id != view.run_id:
            update_run_marker()

    async def run_action(name: str, call) -> None:
        session, csrf = active_tokens()
        try:
            await call(session, csrf)
            ui.notify(name, color="positive")
        except _RUN_ERRORS as exc:
            notice_error(exc)
        refresh_run()

    async def start_run() -> None:
        if run_blockers:
            ui.notify("Run blocked: " + "; ".join(run_blockers[:3]), color="negative",
                      timeout=8000)
            return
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
        save_as_folder = ui.select({"": LIB_LABEL + " (top level)"}, value="",
                                   label="Save in folder").props(
                                       "outlined dense").classes("w-full")
        with ui.row().classes("gap-2 justify-end w-full"):
            ui.button("Cancel", on_click=save_as_dialog.close).props("flat no-caps")
            ui.button("Save as new profile", icon=lucide_icon("save"), on_click=save_as).props(
                "unelevated no-caps").mark("save-as-confirm")
    with ui.dialog() as discard_dialog, ui.card().style("max-width:440px"):
        ui.label("Unsaved changes").classes("panel-heading")
        discard_question = ui.label("").classes("text-sm")
        with ui.row().classes("gap-2 justify-end w-full"):
            ui.button("Keep editing", on_click=discard_dialog.close).props("flat no-caps")
            ui.button("Discard changes", icon=lucide_icon("delete_sweep"), on_click=confirm_discard).props(
                "unelevated no-caps color=negative").mark("confirm-discard")
    with ui.dialog() as folder_dialog, ui.card().classes("w-full").style("max-width:460px"):
        folder_dialog_title = ui.label("").classes("panel-heading")
        folder_dialog_note = ui.label("").classes("text-sm text-grey-8")
        folder_dialog_input = ui.input("Folder name").props(
            "outlined dense autofocus maxlength=80").classes("w-full")
        folder_dialog_target = ui.select({}, label="Destination").props(
            "outlined dense").classes("w-full")
        with ui.row().classes("gap-2 justify-end w-full"):
            ui.button("Cancel", on_click=folder_dialog.close).props("flat no-caps")
            folder_dialog_button = ui.button("OK", on_click=apply_folder_action).props(
                "unelevated no-caps").mark("folder-confirm")
    with ui.dialog() as import_dialog:
        with ui.card().classes("w-full").style("max-width:520px"):
            ui.label("Import canonical CSV / ZIP or legacy six-column CSV").classes(
                "panel-heading")
            ui.label("Legacy CSV needs an explicit reach timeout. Its demo ramp is NOT a "
                     "physical gradient. ZIP keeps legacy originals and provenance. The "
                     "imported profile goes into the folder selected in the explorer.").classes(
                         "text-sm text-orange-9")
            legacy_timeout = ui.number("Legacy reach timeout (seconds)",
                                       min=1, max=2592000).props("outlined")
            ui.upload(on_upload=import_file, auto_upload=True,
                      max_file_size=2 * MAX_BYTES).props("accept=.csv,.zip").classes("w-full")
            ui.button("Close", on_click=import_dialog.close).props("flat")
    with ui.dialog() as history_dialog, ui.card().classes("w-full").style("max-width:440px"):
        ui.label("Immutable Revision History").classes("panel-heading")
        history_label = ui.label("").classes("text-sm text-grey-8")
        with ui.row().classes("items-center gap-2 w-full no-wrap"):
            version_input = ui.number("Revision #", min=1, step=1,
                                      value=1).props("outlined dense").style("width:110px")
            ui.button("View Revision", icon=lucide_icon("visibility"), on_click=browse_revision).props(
                "outline dense no-caps")
        ui.button("Restore Historical as Draft", icon=lucide_icon("restore"),
                  on_click=restore).props("flat dense no-caps")
        ui.label("Historical revisions cannot be edited or replaced. Restoring "
                 "creates a new head only after Save and optimistic revision "
                 "check.").classes("pf-hint")
        with ui.row().classes("justify-end w-full"):
            ui.button("Close", on_click=history_dialog.close).props("flat no-caps")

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
            ui.icon(lucide_icon(icon)).props('aria-hidden="true"').classes("pf-title-icon")
            ui.label(text).classes("panel-heading")

    def icon_button(icon: str, tip: str, handler):
        button = ui.button(icon=lucide_icon(icon), on_click=handler).props(
            f'flat round dense size=sm aria-label="{tip}"').classes("pf-icon-button")
        button.tooltip(tip)
        button.mark(icon)
        return button

    import chamber_web.main as composition
    if hasattr(composition, "watch_chamber_runtime"):
        composition.watch_chamber_runtime(
            composition.chamber_registry(), service.chamber_id, reload=False)

    with page_frame("/profiles", get_dashboard_service(service.chamber_id), title="Profiles"):
        with ui.row().classes("pf-intro items-center no-wrap w-full"):
            ui.label("Persistent Profiles / Revisions").classes("pf-page-title")
            ui.label(mode_text).classes(
                "pf-mode " + ("sim" if profile_execution_is_simulation(service.chamber_id)
                              else "hw"))
            ui.label("Profiles are saved on the server. Editing never starts or controls "
                     "the physical chamber.").classes("pf-intro-note")
        with ui.element("div").classes("pf-layout"):
            # ---------------- left column: test explorer ----------------
            with ui.column().classes("pf-side gap-3"):
                with ui.column().classes("panel gap-2 pf-explorer"):
                    with ui.row().classes("panel-head"):
                        panel_title("account_tree", "Tests")
                        with ui.row().classes("gap-0 no-wrap"):
                            new_folder_button = icon_button(
                                "create_new_folder", "New folder",
                                lambda: open_folder_dialog("new"))
                            rename_button = icon_button(
                                "drive_file_rename_outline", "Rename folder",
                                lambda: open_folder_dialog("rename"))
                            move_button = icon_button(
                                "drive_file_move", "Move to folder",
                                lambda: open_folder_dialog("move"))
                            delete_folder_button = icon_button(
                                "folder_delete", "Delete empty folder",
                                lambda: open_folder_dialog("delete"))
                            icon_button("refresh", "Reload saved profiles", refresh_library)
                    tree_filter = ui.input(placeholder="Filter tests…").props(
                        "outlined dense clearable").classes("w-full")
                    tree = ui.tree([], on_select=tree_selected).props(
                        "no-selection-unset dense").classes("pf-tree w-full")
                    # Match a node's whole path (folder / standard › method), not
                    # just its own label; "search" is lower-cased server-side.
                    tree.props(':filter-method="(node, f) => (node.search || '
                               "node.label || '').includes(String(f).toLowerCase())\"")
                    tree.add_slot("default-header", _TREE_HEADER)
                    # Listen on the stable tree root: the row content is re-created
                    # when the first click selects it, so a row-level listener misses
                    # the double-click.
                    tree.on("dblclick", tree_double_clicked, js_handler=(
                        "(e) => { const n = e.target.closest('[data-node]'); "
                        "if (n) emit(n.dataset.node); }"))

                    def filter_changed(event) -> None:
                        tree.props["filter"] = event.value or ""
                        if event.value:
                            tree.expand()  # show every match
                        tree.update()
                    tree_filter.on_value_change(filter_changed)

                with ui.column().classes("panel gap-2 pf-details"):
                    details_title = ui.label("").classes("pf-details-title")
                    details_text = ui.label("").classes("pf-hint")
                    with ui.column().classes("gap-1 w-full") as profile_box:
                        ui.button("Load into editor", icon=lucide_icon("open_in_new"),
                                  on_click=load_selected).props(
                                      "unelevated no-caps dense").classes("w-full").mark(
                                          "load-selected")
                    with ui.column().classes("gap-2 w-full") as template_box:
                        method_detail = ui.label("").classes("pf-hint")
                        coverage_label = ui.label(
                            "Chamber-reported limits are not a physical qualification. "
                            "85% refers to temperature setpoints only, not test compliance."
                        ).classes("pf-warn")
                        with ui.column().classes("gap-2 w-full"):
                            with ui.element("div").classes("pf-form-grid") as partial_form:
                                partial_min = ui.number(
                                    "ISO step Tmin °C (partial assessment)"
                                ).props("outlined dense")
                                partial_max = ui.number(
                                    "ISO step Tmax °C (partial assessment)"
                                ).props("outlined dense")
                                ui.button(
                                    "Check partial (≥85%)", icon=lucide_icon("fact_check"),
                                    on_click=check_partial_coverage,
                                ).props("outline dense no-caps")
                            recipe_title = ui.label("Method parameters").classes(
                                "pf-details-title")
                            recipe_grid = ui.element("div").classes("pf-form-grid")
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
                            "Load into editor", icon=lucide_icon("open_in_new"),
                            on_click=load_selected,
                        ).props("unelevated dense no-caps").classes("w-full").mark(
                            "load-template")
                        make_candidate_button.disable()
                        ui.label(
                            "Library profiles are temperature/time only: no DUT supply "
                            "switching, humidity or thermal-shock transfer. Loading never "
                            "runs anything; a copy saved under your own name runs only if "
                            "this chamber supports every step. A complete OEM clause and "
                            "physical facility qualification remain mandatory."
                        ).classes("pf-hint")
                    profile_box.set_visibility(False)
                    template_box.set_visibility(False)

            # ---------------- right column: edit, preview, run ----------------
            with ui.column().classes("pf-main gap-3"):
                with ui.column().classes("panel gap-2").props("id=profile-editor"):
                    with ui.row().classes("panel-head"):
                        panel_title("edit_note", "Profile Editor")
                        breadcrumb = ui.label("").classes("pf-breadcrumb")
                    with ui.row().classes("pf-toolbar items-center w-full"):
                        new_button = ui.button("New", icon=lucide_icon("add"), on_click=new_profile).props(
                            "outline no-caps dense")
                        save_button = ui.button("Save Revision", icon=lucide_icon("save"),
                                                on_click=save).props("unelevated no-caps dense")
                        save_as_button = ui.button(
                            "Save as…", icon=lucide_icon("drive_file_rename_outline"),
                            on_click=open_save_as).props("outline no-caps dense")
                        duplicate_button = ui.button(
                            "Duplicate", icon=lucide_icon("content_copy"),
                            on_click=duplicate).props("outline no-caps dense")
                        discard_button = ui.button("Discard", icon=lucide_icon("undo"),
                                                   on_click=discard).props(
                                                       "outline no-caps dense")
                        ui.element("div").classes("pf-toolbar-gap")
                        import_button = ui.button("Import", icon=lucide_icon("upload"),
                                                  on_click=import_dialog.open).props(
                                                      "flat no-caps dense")
                        with ui.dropdown_button("Export", icon=lucide_icon("download"),
                                                auto_close=True).props(
                                                    "flat no-caps dense"):
                            ui.item("Download ZIP (lossless)",
                                    on_click=lambda: export_file("zip")).mark("export-zip")
                            ui.item("Canonical CSV", on_click=lambda: export_file("csv")).mark(
                                "export-csv")
                            ui.item("Spreadsheet-safe CSV",
                                    on_click=lambda: export_file("spreadsheet_csv")).mark(
                                        "export-spreadsheet-csv")
                            ui.label("CSV loses legacy original and legacy ramp provenance. "
                                     "Spreadsheet-safe CSV escapes formula-like notes and is "
                                     "not byte-identical to machine CSV. ZIP is "
                                     "archival.").classes("pf-hint q-pa-sm").style(
                                         "max-width:280px")
                        ui.button("History", icon=lucide_icon("history"),
                                  on_click=history_dialog.open).props("flat no-caps dense")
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
                                    "areaStyle": {"color": "#2379c61a"},
                                    # "Now" marker while this profile is running.
                                    "markLine": {"silent": True, "symbol": "none",
                                                 "animation": False, "data": [],
                                                 "lineStyle": {"color": "#d14343",
                                                               "type": "dashed",
                                                               "width": 2},
                                                 "label": {"formatter": "{b}",
                                                           "position": "insideEndTop",
                                                           "color": "#d14343",
                                                           "fontSize": 10}}}],
                    }).classes("pf-preview")
                    # Steps: toolbar above the grid, help text next to it.
                    with ui.row().classes("pf-steps-head items-center w-full"):
                        ui.label("Steps").classes("section-title")
                        with ui.row().classes("gap-1 flex-wrap"):
                            mutation_buttons = [
                                ui.button("Add Step", icon=lucide_icon("add"),
                                          on_click=lambda: change_step("add")),
                                ui.button("Duplicate Step", icon=lucide_icon("content_copy"),
                                          on_click=lambda: change_step("duplicate")),
                                ui.button("Move Up", icon=lucide_icon("arrow_upward"),
                                          on_click=lambda: change_step("up")),
                                ui.button("Move Down", icon=lucide_icon("arrow_downward"),
                                          on_click=lambda: change_step("down")),
                                ui.button("Delete Step", icon=lucide_icon("delete_outline"),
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
                            run_button = ui.button("Run Loaded Revision", icon=lucide_icon("play_arrow"),
                                                   on_click=start_run).props(
                                                       "unelevated no-caps dense")
                            pause_button = ui.button(
                                "Pause", icon=lucide_icon("pause"),
                                on_click=lambda: run_action(
                                    "Run paused", threaded(execution.pause)),
                            ).props("outline no-caps dense")
                            resume_button = ui.button(
                                "Resume", icon=lucide_icon("play_circle"),
                                on_click=lambda: run_action(
                                    "Run resumed", threaded(execution.resume)),
                            ).props("outline no-caps dense")
                            stop_run_button = ui.button(
                                "Stop Run", icon=lucide_icon("stop"),
                                on_click=lambda: run_action(
                                    "STOP requested", threaded(execution.cancel)),
                            ).props("unelevated no-caps dense color=negative")
                    with ui.column().classes("pf-run-state gap-0 w-full"):
                        run_state_label = ui.label("").classes("pf-run-main")
                        run_detail_label = ui.label("").classes("pf-hint")
                        run_mode_label = ui.label("").classes("pf-warn")
                        run_block_label = ui.label("").classes("pf-block")
                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        stop_confirm_button = ui.button(
                            "Confirm STOP Procedure", icon=lucide_icon("health_and_safety"),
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
    if not can_mutate:
        for button in (new_button, discard_button, duplicate_button, import_button,
                       save_as_button):
            button.disable()
    refresh_library()
    tree.expand([LIB_ROOT])
    tree.update()
    populate()
    run_timer = ui.timer(1.0, refresh_run)
    ui.timer(10.0, update_run_marker)
    refresh_run()
