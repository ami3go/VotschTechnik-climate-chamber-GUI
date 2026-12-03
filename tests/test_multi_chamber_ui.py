"""MC-07 NiceGUI smoke: add a chamber at runtime, switch to it, remove it.

Simulation only; no hardware, network device or operator PIN.
"""
from __future__ import annotations

from typing import Callable

import pytest
from nicegui.testing import User


@pytest.fixture(autouse=True)
def _loopback(monkeypatch):
    original = User.open

    async def open_local(self, path, *, clear_forward_history=True):
        self.http_client.base_url = "http://127.0.0.1:8080"
        return await original(self, path, clear_forward_history=clear_forward_history)
    monkeypatch.setattr(User, "open", open_local)


async def _login_admin(create_user, monkeypatch, tmp_path):
    from chamber_web import main as application
    from chamber_web.security import nicegui as security_ui
    from chamber_web.security.auth import SecurityStore

    store = SecurityStore(tmp_path / "security")
    store.provision_factory_admin()
    monkeypatch.setattr(security_ui, "_store", store)
    monkeypatch.setattr(application._manual_service, "_security", store)
    monkeypatch.setattr(application._manual_service._authorized, "_security", store)
    monkeypatch.setenv("CHAMBER_SECURITY_DIR", str(tmp_path / "storage"))
    user = create_user()
    await user.open("/login")
    user.find("Username").type("admin")
    user.find("Password").type("admin")
    user.find("Sign in").click()
    await user.should_see("Signed in: admin (ADMIN)", retries=30)
    return application, user


async def test_admin_adds_simulator_without_restart_and_switches_to_it(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    application, user = await _login_admin(create_user, monkeypatch, tmp_path)
    await user.open("/chambers")
    await user.should_see("Chambers controlled by this server", retries=30)
    await user.should_see("demo-chamber", retries=30)
    user.find("Display name").type("Second rig")
    user.find("Chamber ID (letters, digits, _ or -)").type("sim-2")
    user.find("Current administrator password").type("admin")
    user.find("Add chamber").click()
    await user.should_see("Chamber sim-2 added and connected", retries=50)
    registry = application.chamber_registry()
    assert registry.has("sim-2")
    assert (tmp_path / "storage" / "chambers.json").exists()
    # Both chambers run side by side.
    assert {s.chamber_id for s in registry.slots() if s.online} == {"demo-chamber", "sim-2"}
    await user.should_see("Second rig", retries=30)
    # With two chambers online the top-bar chamber selector is offered.
    await user.open("/chambers")
    from nicegui import ui
    assert any(getattr(e, "props", {}).get("aria-label") == "Select chamber"
               for e in user.find(ui.select).elements)
    # Switch: the dashboard is now bound to the new chamber.
    user.find(marker="open-sim-2").click()
    await user.should_see("Backend: fake · sim-2", retries=50)


async def test_viewer_sees_chambers_but_no_add_form(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    from chamber_web import main as application
    from chamber_web.security import nicegui as security_ui
    from chamber_web.security.auth import Role, SecurityStore

    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("site_admin", "StrongAdminPassword#1")
    admin = store.login("site_admin", "StrongAdminPassword#1")
    store.create_user(admin.session, admin.csrf, "viewer_user", "ViewerPassword#12",
                      Role.VIEWER)
    monkeypatch.setattr(security_ui, "_store", store)
    monkeypatch.setattr(application._manual_service, "_security", store)
    monkeypatch.setattr(application._manual_service._authorized, "_security", store)
    user = create_user()
    await user.open("/login")
    user.find("Username").type("viewer_user")
    user.find("Password").type("ViewerPassword#12")
    user.find("Sign in").click()
    await user.should_see("Signed in: viewer_user (VIEWER)", retries=30)
    await user.open("/chambers")
    await user.should_see("demo-chamber", retries=30)
    await user.should_see("Installed chamber drivers", retries=30)
    await user.should_not_see("Add a chamber")
    await user.should_not_see("Remove")


async def test_operator_runs_one_profile_on_two_chambers_from_the_chambers_page(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    from nicegui import ui

    from chamber_web.hil.chamber_settings import ChamberSettings
    from chamber_web.pages import profiles as profiles_page

    monkeypatch.setenv("CHAMBER_PROFILE_DB", str(tmp_path / "profiles.sqlite3"))
    profiles_page.get_profile_editor_service.cache_clear()
    application, user = await _login_admin(create_user, monkeypatch, tmp_path)
    registry = application.chamber_registry()
    from chamber_web.security import nicegui as security_ui
    admin = security_ui._store.login("admin", "admin")
    await registry.add(admin.session, admin.csrf, "admin",
                       ChamberSettings(chamber_type="simulator", chamber_id="sim-2"))
    editor = profiles_page.get_profile_editor_service("demo-chamber")
    editor.save(editor.new_draft())

    await user.open("/chambers")
    await user.should_see("Run a profile on several chambers", retries=30)
    by_label = {getattr(e, "props", {}).get("label"): e for e in user.find(ui.select).elements}
    by_label["Saved profile (current revision)"].set_value(
        next(iter(by_label["Saved profile (current revision)"].options)))
    by_label["Run on chambers"].set_value(["demo-chamber", "sim-2"])
    user.find("Start / schedule group").click()
    await user.should_see("Group started on all chambers", retries=50)
    group = application.group_runs().groups()[0]
    assert group.status == "RUNNING"
    assert {m.chamber_id for m in group.members} == {"demo-chamber", "sim-2"}
    # The group list redraws after the start; allow a slow CI runner to catch up.
    await user.should_see(marker=f"stop-group-{group.group_id}", retries=50)
    user.find(marker=f"stop-group-{group.group_id}").click()
    await user.should_see("STOP sent to each chamber", retries=50)


async def test_remove_dialog_survives_the_periodic_tile_refresh(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    """Regression: the password dialog was parented to the Remove button inside the
    refreshable tile grid, so the 2 s refresh timer deleted it before the operator
    could type the password."""
    import asyncio

    from chamber_web.hil.chamber_settings import ChamberSettings

    application, user = await _login_admin(create_user, monkeypatch, tmp_path)
    registry = application.chamber_registry()
    from chamber_web.security import nicegui as security_ui
    admin = security_ui._store.login("admin", "admin")
    await registry.add(admin.session, admin.csrf, "admin",
                       ChamberSettings(chamber_type="simulator", chamber_id="sim-2"))

    await user.open("/chambers")
    await user.should_see(marker="remove-sim-2", retries=30)
    user.find(marker="remove-sim-2").click()
    await user.should_see("Remove chamber sim-2?", retries=30)
    # Outlive at least one tick of the 2 s tile refresh timer.
    await asyncio.sleep(2.5)
    await user.should_see("Remove chamber sim-2?")
    user.find("Administrator password").type("admin")
    user.find("Confirm").click()
    await user.should_see("Chamber sim-2 removed", retries=50)
    assert not registry.has("sim-2")


async def test_admin_sees_the_plugins_page(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    _application, user = await _login_admin(create_user, monkeypatch, tmp_path)
    await user.open("/chambers")
    await user.should_see("Manage plugins", retries=30)
    await user.open("/plugins")
    await user.should_see("Chamber drivers", retries=30)
    await user.should_see("Vötsch climate chamber (TCP/IP)", retries=30)
    await user.should_see("chamber-adapter-votsch", retries=30)


async def test_viewer_cannot_open_the_plugins_page(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    from chamber_web import main as application
    from chamber_web.security import nicegui as security_ui
    from chamber_web.security.auth import Role, SecurityStore

    store = SecurityStore(tmp_path / "security")
    store.bootstrap_admin("site_admin", "StrongAdminPassword#1")
    admin = store.login("site_admin", "StrongAdminPassword#1")
    store.create_user(admin.session, admin.csrf, "viewer_user", "ViewerPassword#12",
                      Role.VIEWER)
    monkeypatch.setattr(security_ui, "_store", store)
    monkeypatch.setattr(application._manual_service, "_security", store)
    monkeypatch.setattr(application._manual_service._authorized, "_security", store)
    user = create_user()
    await user.open("/login")
    user.find("Username").type("viewer_user")
    user.find("Password").type("ViewerPassword#12")
    user.find("Sign in").click()
    await user.should_see("Signed in: viewer_user (VIEWER)", retries=30)
    await user.open("/chambers")
    await user.should_not_see("Manage plugins")
    await user.open("/plugins")
    # Redirected to the dashboard instead of the admin-only page.
    await user.should_see("Backend: fake", retries=50)
    await user.should_not_see("Check for updates")


async def test_admin_checks_for_plugin_updates_from_a_local_index(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    import json

    from chamber_web import plugin_updates
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"schema": 1, "plugins": {
        "votsch": {"version": "9.0.0", "notes": "test release"},
        "automotive": {"version": "1.1.0"}}}))
    # A local index keeps the check offline (no upstream request).
    monkeypatch.setenv(plugin_updates.UPDATE_INDEX_ENV, str(index))
    _application, user = await _login_admin(create_user, monkeypatch, tmp_path)
    await user.open("/plugins")
    await user.should_see("Profile libraries", retries=30)
    await user.should_see("Automotive temperature standards", retries=30)
    user.find(marker="check-updates").click()
    await user.should_see("1 update available", retries=50)
    await user.should_see("votsch (driver adapter) 1.0.0 → 9.0.0: update available",
                          retries=30)
    await user.should_see("automotive (profile library) 1.1.0: up to date", retries=30)
