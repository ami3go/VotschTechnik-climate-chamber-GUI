"""NiceGUI chamber auto-detect and physical add on the Chambers page.

Discovery is read-only and never saves or connects. Adding a physical chamber
is exercised with the Vötsch connection patched to fail, so no socket is opened
(the chamber is saved and shown offline).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Candidate:
    address: str
    model: str
    serial_number: str


async def _admin(create_user, monkeypatch, tmp_path, discovery=None, store=None,
                 password="admin"):
    from chamber_web import main as application
    from chamber_web.security import nicegui as security_ui
    from chamber_web.security.auth import SecurityStore

    if store is None:
        store = SecurityStore(tmp_path / "security")
        store.provision_factory_admin()
    monkeypatch.setattr(security_ui, "_store", store)
    monkeypatch.setattr(application._manual_service, "_security", store)
    monkeypatch.setattr(application._manual_service._authorized, "_security", store)
    if discovery is not None:
        # Discovery now runs through the adapter registry's votsch hook.
        from chamber_web.adapters import votsch as votsch_adapter
        monkeypatch.setattr(votsch_adapter, "discover_votsch_chambers", discovery)
    monkeypatch.setenv("CHAMBER_SECURITY_DIR", str(tmp_path / "storage"))
    user = create_user()
    await user.open("/login")
    user.find("Username").type("admin")
    user.find("Password").type(password)
    user.find("Sign in").click()
    await user.should_see("Signed in: admin (ADMIN)", retries=30)
    await user.open("/chambers")
    await user.should_see("Add a chamber", retries=30)
    return application, user


async def _choose_votsch(user):
    from nicegui import ui
    for element in user.find(ui.select).elements:
        if getattr(element, "props", {}).get("label") == "Driver":
            element.set_value("votsch")
            await user.should_see("Auto-detect chambers", retries=30)
            return
    raise AssertionError("Driver select not found")


async def test_admin_can_scan_and_select_without_saving(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    scopes = []

    def fake_discovery(network):
        scopes.append(network)
        return [Candidate("192.168.10.20", "LabEvent T", "ABC123")]
    application, user = await _admin(create_user, monkeypatch, tmp_path, fake_discovery)
    await _choose_votsch(user)
    user.find("Chamber IP or private subnet").type("192.168.10.0/24")
    user.find("Auto-detect chambers").click()
    await user.should_see("ABC123", retries=30)
    user.find("Select").click()
    await user.should_see("Address and serial filled", retries=30)
    assert scopes == ["192.168.10.0/24"]
    # Selection is an unsaved draft; no chamber added, nothing saved.
    assert not (tmp_path / "storage" / "chambers.json").exists()
    assert [s.chamber_id for s in application.chamber_registry().slots()] == ["demo-chamber"]


async def test_verify_configured_ip_uses_the_address_field(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    scopes = []

    def fake_discovery(scope):
        scopes.append(scope)
        return [Candidate("192.168.10.20", "LabEvent T", "ABC123")] if scope else []
    _, user = await _admin(create_user, monkeypatch, tmp_path, fake_discovery)
    await _choose_votsch(user)
    user.find("IP address (private IPv4)").type("192.168.10.20")
    user.find("Verify this IP").click()
    await user.should_see("ABC123", retries=30)
    assert scopes == ["192.168.10.20"]


async def test_discovery_failure_displays_specific_error(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    scopes = []

    def fake_discovery(scope):
        scopes.append(scope)
        raise RuntimeError("TCP 2049 connection refused; check S!MPAC service")
    _, user = await _admin(create_user, monkeypatch, tmp_path, fake_discovery)
    await _choose_votsch(user)
    user.find("Chamber IP or private subnet").type("192.168.1.42")
    user.find("Auto-detect chambers").click()
    await user.should_see("TCP 2049 connection refused", retries=30)
    assert scopes == ["192.168.1.42"]


async def test_scan_local_networks_ignores_configured_ip(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    scopes = []

    def fake_discovery(scope):
        scopes.append(scope)
        return []
    _, user = await _admin(create_user, monkeypatch, tmp_path, fake_discovery)
    await _choose_votsch(user)
    user.find("IP address (private IPv4)").type("192.168.10.20")
    user.find("Scan local networks").click()
    for _ in range(30):
        if scopes:
            break
        await asyncio.sleep(0.05)
    assert scopes == [None]
    await user.should_see("No compatible Vötsch/Weiss chambers", retries=30)


def _no_socket(monkeypatch):
    """Physical connect fails before any network I/O; the chamber is saved offline."""
    from chamber_web.adapters import votsch
    from chamber_web.domain.chamber import ChamberConnectionError

    calls = []

    def refuse(self):
        calls.append(self._ip)
        raise ChamberConnectionError("test: connection disabled")
    monkeypatch.setattr(votsch.VotschBackend, "connect", refuse)
    return calls


async def _fill_physical(user):
    await _choose_votsch(user)
    user.find("Chamber ID (letters, digits, _ or -)").type("lab-1")
    user.find("IP address (private IPv4)").type("192.168.10.20")
    user.find("Expected serial number").type("ABC123")


@pytest.mark.parametrize("changed_password", [False, True])
async def test_physical_chamber_add_with_factory_pin_warning(
        create_user: Callable[[], User], monkeypatch, tmp_path, changed_password):
    """Adding succeeds with a factory PIN (advisory only); no hardware connection."""
    from chamber_web.security.auth import SecurityStore

    store = SecurityStore(tmp_path / "security")
    store.provision_factory_admin()
    password = "admin"
    if changed_password:
        original = store.login("admin", "admin")
        store.change_password(original.session, original.csrf, "admin",
                              "ChangedPassword#123")
        store = SecurityStore(tmp_path / "security")  # simulate restart
        password = "ChangedPassword#123"
        assert store.factory_credentials_active() == (False, True)
    calls = _no_socket(monkeypatch)
    application, user = await _admin(create_user, monkeypatch, tmp_path, store=store,
                                     password=password)
    await _fill_physical(user)
    user.find("Current administrator password").type(password)
    user.find("Add chamber").click()
    await user.should_see("saved but offline", retries=50)
    await user.should_see("factory PIN" if changed_password else "Factory administrator", retries=30)
    target = tmp_path / "storage" / "chambers.json"
    assert target.exists()
    saved = json.loads(target.read_text(encoding="utf-8"))["chambers"]
    assert {(c["chamber_id"], c["address"]) for c in saved} >= {("lab-1", "192.168.10.20")}
    assert calls == ["192.168.10.20"]
    assert not application.chamber_registry().slot("lab-1").online
    assert store.factory_credentials_active() == (
        (False, True) if changed_password else (True, True))


async def test_physical_chamber_add_gets_full_control_without_mode_choice(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    _no_socket(monkeypatch)
    _, user = await _admin(create_user, monkeypatch, tmp_path)
    await _fill_physical(user)
    await user.should_see("Operators get full control")
    for gone in ("Supervised operation: a trained person is present at this chamber",
                 "Isolated lab mode (unattended profile runs)",
                 "Supervised Operational Mode (independent watchdog required)"):
        await user.should_not_see(gone)
    user.find("Current administrator password").type("admin")
    user.find("Add chamber").click()
    await user.should_see("saved but offline", retries=50)
    saved = json.loads((tmp_path / "storage" / "chambers.json").read_text(
        encoding="utf-8"))["chambers"]
    entry = next(c for c in saved if c["chamber_id"] == "lab-1")
    assert entry["lab_mode"] is True
    assert entry["operational_mode"] is False
    assert entry["h02_permit_file"] == "" and entry["h02_witness"] == ""


async def test_invalid_physical_chamber_is_refused_without_connecting(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    calls = _no_socket(monkeypatch)
    _, user = await _admin(create_user, monkeypatch, tmp_path)
    await _choose_votsch(user)
    user.find("Chamber ID (letters, digits, _ or -)").type("bad-1")
    user.find("IP address (private IPv4)").type("8.8.8.8")
    user.find("Expected serial number").type("ABC123")
    user.find("Current administrator password").type("admin")
    user.find("Add chamber").click()
    await user.should_see("Add refused", retries=50)
    assert calls == []
    assert not (tmp_path / "storage" / "chambers.json").exists()


async def test_admin_lan_switch_applies_without_restart(
        create_user: Callable[[], User], monkeypatch, tmp_path):
    from nicegui import ui

    application, user = await _admin(create_user, monkeypatch, tmp_path)
    registry = application.chamber_registry()
    await user.open("/admin")
    await user.should_see("Physical chambers over LAN", retries=30)
    await user.should_see("Current: ALLOWED")
    switch = user.find(kind=ui.switch, content="Allow physical chambers over LAN")
    switch.click()
    user.find("Administrator password to save LAN setting").type("admin")
    user.find("Save LAN setting").click()
    await user.should_see("Current: REFUSED", retries=30)
    assert registry.lan_allowed is False
    saved = json.loads((tmp_path / "storage" / "server_settings.json").read_text(
        encoding="utf-8"))
    assert saved["allow_lan"] is False and saved["saved_by"] == "admin"
