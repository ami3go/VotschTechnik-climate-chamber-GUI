"""G03-C/G08-min NiceGUI browser-session integration (simulated backend only)."""
import asyncio
import contextlib
from typing import Callable

import pytest

from nicegui import ui
from nicegui.testing import User

from chamber_web.security.auth import Role, SecurityStore


@pytest.fixture(autouse=True)
def _trusted_loopback_test_client(monkeypatch):
    """Exercise NiceGUI pages using the same Host and peer as the W01 loopback server.

    Only the in-process NiceGUI test client is adjusted. Production ASGI Host,
    Origin and client-address validation remains untouched and fail-closed.
    """
    from nicegui.testing.user import User

    original_open = User.open

    async def open_with_localhost(self, path, *, clear_forward_history=True):
        self.http_client.base_url = "http://127.0.0.1:8080"
        return await original_open(self, path,
                                   clear_forward_history=clear_forward_history)

    monkeypatch.setattr(User, "open", open_with_localhost)


async def test_profiles_page_requires_login_and_persists_between_sessions(
    create_user: Callable[[], User], monkeypatch, tmp_path,
) -> None:
    from chamber_web.security import nicegui as security_ui
    from chamber_web.pages.profiles import _grid_columns, get_profile_editor_service

    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    admin_tokens = store.login("test_admin", "StrongAdminPassword#1")
    store.create_user(admin_tokens.session, admin_tokens.csrf,
                      "test_viewer", "StrongViewerPassword#2", Role.VIEWER)
    monkeypatch.setattr(security_ui, "_store", store)

    # The profile library belongs to the server, but entry is authenticated.
    user = create_user()
    await user.open("/profiles")
    await user.should_see("sign in")
    await user.should_see("Username")

    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.should_see("SIMULATION", retries=50)
    await user.open("/profiles")
    await user.should_see("Persistent Profiles / Revisions")
    await user.should_see("Profile Library")
    await user.should_see("Automotive Temperature Standards Library")
    await user.should_see("86 researched standards")
    await user.should_see("Library templates themselves never run")
    # Selecting a partial method in the explorer shows its parameters and coverage.
    user.find(ui.tree).trigger("update:selected", "method:S001:ISO-STEP")
    await user.should_see("Check partial (≥85%)")
    await user.should_see("Load into editor")
    await user.should_see("Loading shows every setpoint")
    await user.should_see("Profile Editor")
    await user.should_see("Outputs use ON / OFF / UNCHANGED")
    columns = {column["field"]: column for column in _grid_columns()}
    assert columns["chamber_run"]["cellEditorParams"]["values"] == [
        "UNCHANGED", "ON", "OFF",
    ]
    assert {"compressed_air", "dryer", "digital_outputs"} <= columns.keys()
    await user.should_see("New Temperature Profile")
    await user.should_see("Spreadsheet-safe CSV")
    user.find("History").click()
    await user.should_see("Immutable Revision History")
    await user.should_see("Saved revisions run only against the simulated chamber")
    await user.should_see("Profile Run")
    await user.should_see("No profile run since server start")

    viewer = create_user()
    await viewer.open("/login")
    viewer.find("Username").type("test_viewer")
    viewer.find("Password").type("StrongViewerPassword#2")
    viewer.find("Sign in").click()
    await viewer.should_see("SIMULATION")
    await viewer.open("/profiles")
    await viewer.should_see("Persistent Profiles / Revisions")

    # No browser page may retain access once the session is revoked.
    store.logout(admin_tokens.session)  # Different admin session: does not revoke browser's token.
    await user.open("/profiles")
    await user.should_see("Persistent Profiles / Revisions")
    assert get_profile_editor_service().chamber_id  # One server-assigned chamber, not browser-defined.


async def test_revoked_profile_page_cannot_be_reentered(
    create_user: Callable[[], User], monkeypatch, tmp_path,
) -> None:
    from chamber_web.security import nicegui as security_ui

    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    monkeypatch.setattr(security_ui, "_store", store)
    browser_sessions = []
    login = store.login

    def record_login(*args, **kwargs):
        issued = login(*args, **kwargs)
        browser_sessions.append(issued.session)
        return issued

    monkeypatch.setattr(store, "login", record_login)
    user = create_user()
    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.open("/profiles")
    await user.should_see("Persistent Profiles / Revisions")
    store.logout(browser_sessions[0])
    await user.open("/profiles")
    await user.should_see("sign in")


async def test_operator_runs_saved_revision_and_stops_it(
    create_user: Callable[[], User], monkeypatch, tmp_path,
) -> None:
    """Simulated FakeBackend only: the run is server-owned and STOP is verified."""
    from nicegui import ui
    from chamber_web.security import nicegui as security_ui
    from chamber_web.pages.profiles import (get_profile_editor_service,
                                            get_profile_execution_service)

    monkeypatch.setenv("CHAMBER_PROFILE_DB", str(tmp_path / "profiles.sqlite3"))
    get_profile_editor_service.cache_clear()
    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    monkeypatch.setattr(security_ui, "_store", store)
    editor = get_profile_editor_service()
    draft = editor.edit_step(editor.new_draft(), 0, "dwell_s", "0")
    saved = editor.save(editor.set_metadata(draft, "name", "UI run profile"))

    user = create_user()
    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.should_see("SIMULATION", retries=50)
    await user.open("/profiles")
    await user.should_see("Profile Run")
    # The saved profile is a file in the explorer tree; double-click loads it.
    user.find(ui.tree).trigger("dblclick", "profile:" + saved.profile_id)
    await user.should_see("Loaded latest persisted revision")
    user.find("Run Loaded Revision").click()
    await user.should_see("Started revision 1 in simulation", retries=50)
    runner = get_profile_execution_service().runner
    assert runner is not None and runner.snapshot.profile_name == "UI run profile"
    await user.should_see("UI run profile rev 1", retries=50)
    # The temperature preview shows a "Now" marker for the running profile.
    chart = next(iter(user.find(ui.echart).elements))
    mark = chart.options["series"][0]["markLine"]
    for _ in range(100):
        if mark["data"]:
            break
        await asyncio.sleep(0.05)
    assert mark["data"] and mark["data"][0]["name"].startswith("Now · step 1/")
    assert mark["data"][0]["xAxis"] >= 0

    user.find("Stop Run").click()
    # STOP runs off the event loop after durable audit writes; Windows CI
    # fsync latency can exceed NiceGUI's default ~0.3 s should_see window.
    for _ in range(200):
        if runner.state is not None and runner.state.value in (
            "CANCELLED", "FAULT", "UNKNOWN",
        ):
            break
        await asyncio.sleep(0.05)
    assert runner.state.value == "CANCELLED"
    await user.should_see("STOP requested", retries=50)
    await user.should_see("CANCELLED", retries=50)
    await user.should_see(
        "Verified STOP · next Run Profile rechecks and rearms safely", retries=50)
    assert mark["data"] == []  # removed as soon as the run ends
    assert get_profile_execution_service().view(
        store.login("test_admin", "StrongAdminPassword#1").session).can_start
    get_profile_editor_service.cache_clear()


async def test_revoked_session_cannot_export_profile_revision(
    create_user: Callable[[], User], monkeypatch, tmp_path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """G08/G03: exports revalidate session and permission at event dispatch."""
    from nicegui import ui
    from chamber_web.security import nicegui as security_ui
    from chamber_web.pages.profiles import get_profile_editor_service

    monkeypatch.setenv("CHAMBER_PROFILE_DB", str(tmp_path / "profiles.sqlite3"))
    get_profile_editor_service.cache_clear()
    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    monkeypatch.setattr(security_ui, "_store", store)
    editor = get_profile_editor_service()
    draft = editor.edit_step(editor.new_draft(), 0, "dwell_s", "0")
    saved = editor.save(editor.set_metadata(draft, "name", "Export profile"))
    browser_sessions = []
    login = store.login

    def record_login(*args, **kwargs):
        issued = login(*args, **kwargs)
        browser_sessions.append(issued.session)
        return issued

    monkeypatch.setattr(store, "login", record_login)
    user = create_user()
    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.should_see("SIMULATION", retries=50)
    await user.open("/profiles")
    await user.should_see("Profile Editor")
    # The saved profile is a file in the explorer tree; double-click loads it.
    user.find(ui.tree).trigger("dblclick", "profile:" + saved.profile_id)
    await user.should_see("Loaded latest persisted revision")

    user.find(marker="export-zip").click()
    response = await user.download.next()
    assert response.status_code == 200
    assert response.content.startswith(b"PK")

    store.logout(browser_sessions[0])
    with contextlib.suppress(Exception):
        user.find(marker="export-zip").click()
        await asyncio.sleep(0.3)
    with pytest.raises(TimeoutError):
        await user.download.next(timeout=0.5)
    # The refused handler logs an expected AuthenticationError; consume it so
    # the NiceGUI user fixture's "unexpected ERROR logs" guard stays strict.
    caplog.clear()
    get_profile_editor_service.cache_clear()


async def test_library_template_loads_into_editor_and_runs_after_save_as(
    create_user: Callable[[], User], monkeypatch, tmp_path,
) -> None:
    """Library -> editor shows every step -> Save as new name -> regular runnable profile."""
    from chamber_web.security import nicegui as security_ui
    from chamber_web.pages import profiles as profiles_page
    from chamber_web.domain.profile import is_unapproved_automotive_template

    monkeypatch.setenv("CHAMBER_PROFILE_DB", str(tmp_path / "profiles.sqlite3"))
    profiles_page.get_profile_editor_service.cache_clear()
    monkeypatch.setattr(profiles_page, "_execution_service", None)
    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    monkeypatch.setattr(security_ui, "_store", store)

    user = create_user()
    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.should_see("SIMULATION", retries=50)
    await user.open("/profiles")
    await user.should_see("Automotive Temperature Standards Library")
    # Explorer: Automotive library > category > ISO 16750-4 > ISO-STEP.
    user.find(ui.tree).trigger("update:selected", "method:S001:ISO-STEP")
    await user.should_see("Check partial (≥85%)")
    user.find(marker="load-template").click()
    await user.should_see("LIBRARY TEMPLATE", retries=30)

    # Every generated step is in the editor grid.
    grid = user.find(ui.aggrid).elements.pop()
    rows = grid.options["rowData"]
    assert len(rows) > 10
    assert {row["target_temperature_c"] for row in rows} >= {"-40", "85"}

    # Save on a template asks for a new name; the template itself never runs.
    user.find("Save Revision").click()
    await user.should_see("Save as new profile", retries=30)
    user.find("New profile name").type("My ISO step sweep")
    user.find(marker="save-as-confirm").click()
    await user.should_see("Saved as new profile", retries=30)
    editor = profiles_page.get_profile_editor_service()
    headers = editor.profiles()
    assert [h.name for h in headers] == ["My ISO step sweep"]
    saved = editor.open(headers[0].profile_id)
    assert not is_unapproved_automotive_template(saved.profile)
    assert len(saved.profile.steps) == len(rows)

    user.find("Run Loaded Revision").click()
    await user.should_see("Started revision 1 in simulation", retries=50)
    user.find("Stop Run").click()
    await user.should_see("STOP requested", retries=50)


async def test_explorer_folders_save_move_and_unsaved_changes_prompt(
    create_user: Callable[[], User], monkeypatch, tmp_path,
) -> None:
    """Explorer: create a folder, save a new profile into it, move it, guard edits."""
    from chamber_web.security import nicegui as security_ui
    from chamber_web.pages import profiles as profiles_page

    monkeypatch.setenv("CHAMBER_PROFILE_DB", str(tmp_path / "profiles.sqlite3"))
    profiles_page.get_profile_editor_service.cache_clear()
    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    monkeypatch.setattr(security_ui, "_store", store)
    editor = profiles_page.get_profile_editor_service()
    other = editor.save(editor.set_metadata(editor.new_draft(), "name", "Other test"))

    user = create_user()
    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.should_see("SIMULATION", retries=50)
    await user.open("/profiles")
    await user.should_see("Profile Library")
    tree = user.find(ui.tree)

    # New folder at the top level of the Profile Library.
    tree.trigger("update:selected", "lib")
    user.find(marker="create_new_folder").click()
    await user.should_see("Create in: Profile Library")
    user.find("Folder name").type("OEM A")
    user.find(marker="folder-confirm").click()
    await user.should_see("Folder “OEM A” created", retries=30)
    folder = editor.folders()[0]
    assert folder.name == "OEM A" and folder.parent_id is None

    # With the folder selected, a new profile is saved into it.
    user.find("New").click()
    await user.should_see("Profile Library › OEM A › New profile (unsaved)")
    user.find("Save Revision").click()
    await user.should_see("Saved immutable revision 1", retries=30)
    new = next(h for h in editor.profiles() if h.profile_id != other.profile_id)
    assert editor.placements() == {new.profile_id: folder.folder_id}
    await user.should_see("Profile Library › OEM A › New Temperature Profile")

    # Move the other profile into the folder: no new revision is created.
    tree.trigger("update:selected", "profile:" + other.profile_id)
    user.find(marker="drive_file_move").click()
    await user.should_see("Move “Other test” to:")
    destination = next(e for e in user.find(ui.select).elements
                       if e.props.get("label") == "Destination")
    destination.value = folder.folder_id
    user.find(marker="folder-confirm").click()
    await user.should_see("Moved “Other test”", retries=30)
    assert editor.placements()[other.profile_id] == folder.folder_id
    assert editor.open(other.profile_id).expected_revision == 1

    # Unsaved edits: loading another test asks first; Keep editing keeps them.
    user.find("Profile name").clear().type("Edited name")
    tree.trigger("dblclick", "profile:" + other.profile_id)
    await user.should_see("Discard them and load the selected profile?")
    user.find("Keep editing").click()
    tree.trigger("dblclick", "profile:" + other.profile_id)
    await user.should_see("Discard them and load the selected profile?")
    user.find(marker="confirm-discard").click()
    await user.should_see("Loaded latest persisted revision", retries=30)
    await user.should_see("Profile Library › OEM A › Other test")

    # A non-empty folder cannot be deleted.
    tree.trigger("update:selected", "folder:" + folder.folder_id)
    user.find(marker="folder_delete").click()
    user.find(marker="folder-confirm").click()
    await user.should_see("Only empty folders can be deleted", retries=30)
    assert editor.folders()
    profiles_page.get_profile_editor_service.cache_clear()


async def test_library_templates_load_one_after_another_without_discard_prompt(
    create_user: Callable[[], User], monkeypatch, tmp_path,
) -> None:
    """A freshly loaded template is not an unsaved edit; research methods explain why not."""
    from chamber_web.security import nicegui as security_ui
    from chamber_web.pages import profiles as profiles_page

    monkeypatch.setenv("CHAMBER_PROFILE_DB", str(tmp_path / "profiles.sqlite3"))
    profiles_page.get_profile_editor_service.cache_clear()
    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("test_admin", "StrongAdminPassword#1")
    monkeypatch.setattr(security_ui, "_store", store)

    user = create_user()
    await user.open("/login")
    user.find("Username").type("test_admin")
    user.find("Password").type("StrongAdminPassword#1")
    user.find("Sign in").click()
    await user.should_see("SIMULATION", retries=50)
    await user.open("/profiles")
    await user.should_see("Profile Library")
    tree = user.find(ui.tree)
    name = next(e for e in user.find(ui.input).elements
                if e.props.get("label") == "Profile name")

    for method in ("ISO-COLD-STORAGE", "ISO-HOT-OP", "IEC-COLD-METHOD"):
        tree.trigger("dblclick", f"method:{'S002' if method.startswith('IEC') else 'S001'}:"
                                 + method)
        for _ in range(50):
            if method in name.value:
                break
            await asyncio.sleep(0.05)
        assert method in name.value  # loaded directly, no discard prompt in between

    # Editing the template makes it an unsaved change again: then we do ask.
    user.find("Profile name").clear().type("My edit")
    tree.trigger("dblclick", "method:S001:ISO-COLD-OP")
    await user.should_see("Discard them and load the library template?")
    user.find("Keep editing").click()

    # Every method loads: a research method becomes a parametric profile whose
    # open values (Tmin, Tmax, holds, cycles) are operator parameters.
    tree.trigger("update:selected", "method:S001:ISO-CYCLE-SMALL")
    await user.should_see("Set the method parameters below")
    await user.should_see("Hold at Tmin (min)")
    tree.trigger("dblclick", "method:S001:ISO-CYCLE-SMALL")
    await user.should_see("Discard them and load the library template?")
    user.find(marker="confirm-discard").click()
    await user.should_see("ISO-CYCLE-SMALL (parametric)", retries=30)
    grid = user.find(ui.aggrid).elements.pop()
    assert [r["target_temperature_c"] for r in grid.options["rowData"]] == [
        "-40", "23", "85", "23"]
    repeats = next(e for e in user.find(ui.number).elements
                   if e.props.get("label") == "Repeats")
    assert repeats.value == 30

    # Open values must be set before loading.
    tree.trigger("update:selected", "method:S001:ISO-CYCLE-HEAVY")
    await user.should_see("Hold at Tmin (min) *")
    tree.trigger("dblclick", "method:S001:ISO-CYCLE-HEAVY")
    await user.should_see("Set these parameters first: Hold at Tmin (min)", retries=30)
    user.find(marker="param-hold_tmin").type("45")
    user.find(marker="param-hold_tmax").type("45")
    user.find(marker="load-template").click()
    await user.should_see("ISO-CYCLE-HEAVY (parametric)", retries=30)

    # Standards without a public schedule offer generic test-family profiles.
    tree.trigger("update:selected", "method:S044:S044-SHOCK")
    await user.should_see("GENERIC test-family profile")
    user.find(marker="param-Tmin").type("-40")
    user.find(marker="param-Tmax").type("90")
    user.find(marker="param-hold_tmin").type("30")
    user.find(marker="param-hold_tmax").type("30")
    user.find(marker="param-cycles").type("10")
    user.find(marker="load-template").click()
    await user.should_see("S044-SHOCK (parametric)", retries=30)

    # A profile the chamber cannot do still loads and saves, but Run is blocked.
    tree.trigger("update:selected", "method:S028:LV-K-03")
    user.find(marker="load-template").click()
    await user.should_see("LV-K-03 (partially)", retries=30)
    user.find("Save Revision").click()
    await user.should_see("Save as new profile", retries=30)
    user.find("New profile name").type("K-03 cold")
    user.find(marker="save-as-confirm").click()
    await user.should_see("Saved as new profile", retries=30)
    await user.should_see("This chamber cannot run the loaded profile", retries=30)
    run = next(e for e in user.find(ui.button).elements
               if e.text == "Run Loaded Revision")
    for _ in range(40):
        if not run.enabled:
            break
        await asyncio.sleep(0.05)
    assert not run.enabled
    profiles_page.get_profile_editor_service.cache_clear()
