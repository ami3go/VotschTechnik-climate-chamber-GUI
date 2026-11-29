"""MC-01…MC-05: multi-chamber runtime, live add/remove, isolated driver adapters.

Software-only: simulators and in-memory fake "physical" adapters. No chamber,
network device or operator PIN is used.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from chamber_web.adapters.fake import FakeBackend
from chamber_web.adapters.registry import (
    BUILT_IN_ADAPTERS, BUNDLED_PLUGINS, AdapterContext, AdapterRegistry, AdapterSpec,
)
from chamber_web.domain.chamber import (
    ChamberConnectionError, ChamberIdentity, ChamberSafetyError, OperationState,
)
from chamber_web.domain.config import ChamberConfig
from chamber_web.hil.chamber_catalog import load_catalog, save_catalog
from chamber_web.hil.chamber_settings import ChamberSettings
from chamber_web.security.auth import AuthenticationError, AuthorizationError, SecurityStore
from chamber_web.security.deployment import DeploymentPolicy
from chamber_web.composition.chamber_registry import ChamberRegistry

PASSWORD = "StrongAdminPassword#1"


class FakePhysicalBackend(FakeBackend):
    """In-memory stand-in for a hardware driver (never opens a socket)."""
    simulation_only = False
    physical_authorized = True

    def __init__(self, chamber_id: str, serial: str):
        super().__init__(chamber_id)
        self._identity = ChamberIdentity(chamber_id, "fakehw", "TestCo", "HW-1",
                                         serial, False)


class UnreachableBackend(FakePhysicalBackend):
    def connect(self) -> None:
        raise ChamberConnectionError("no route to chamber")


class NeverStopsBackend(FakeBackend):
    def stop(self) -> None:  # STOP accepted but readback stays RUNNING
        self._running = True


def physical_spec(key="fakehw", backend=FakePhysicalBackend):
    return AdapterSpec(key, "Fake hardware", True,
                       lambda ctx: backend(ctx.config.chamber_id,
                                           ctx.authorization.expected_serial))


def physical_settings(chamber_id="hw-1", address="192.168.50.10", serial="SN1",
                      chamber_type="fakehw"):
    return ChamberSettings(chamber_type=chamber_type, chamber_id=chamber_id, address=address,
                           expected_serial=serial, temperature_min_c=15.0,
                           temperature_max_c=35.0, person_present_acknowledged=True,
                           label=f"Rig {chamber_id}")


class _Point:
    def __init__(self, name, loader):
        self.name, self._loader = name, loader

    def load(self):
        return self._loader()


class AdapterRegistryTests(unittest.TestCase):
    def test_built_ins_are_registered(self):
        registry = AdapterRegistry()
        self.assertEqual({s.key for s in registry.available()}, {"simulator", "votsch"})
        self.assertFalse(registry.is_physical("simulator"))
        self.assertTrue(registry.is_physical("votsch"))
        with self.assertRaisesRegex(ChamberSafetyError, "Unknown"):
            registry.get("nope")

    def test_votsch_is_a_bundled_plugin_not_a_built_in(self):
        self.assertNotIn("votsch", {s.key for s in BUILT_IN_ADAPTERS})
        spec = AdapterRegistry().get("votsch")
        self.assertEqual(spec.source, "bundled plugin")
        self.assertIsNotNone(spec.discover)
        self.assertNotIn("votsch", {s.key for s in AdapterRegistry(bundled=False).available()})
        # The compatibility alias is the very same module as the plugin backend.
        from chamber_adapter_votsch import backend

        from chamber_web.adapters import votsch
        self.assertIs(votsch, backend)

    def test_broken_bundled_plugin_is_isolated(self):
        with patch.dict("chamber_web.adapters.registry.BUNDLED_PLUGINS",
                        {"ghost": ("ghost", "chamber_adapter_ghost.adapter", "adapter_spec")}):
            registry = AdapterRegistry()
        unavailable = {u.name: u.error for u in registry.unavailable()}
        self.assertIn("ModuleNotFoundError", unavailable["ghost"])
        self.assertTrue(registry.get("simulator"))

    def test_allow_listing_a_bundled_plugin_does_not_duplicate_it(self):
        registry = AdapterRegistry()
        registry.load_plugins("votsch", entry_points=[
            _Point("votsch", lambda: (_ for _ in ()).throw(AssertionError("loaded twice")))])
        self.assertEqual(registry.unavailable(), ())
        self.assertEqual(registry.get("votsch").source, "bundled plugin")

    def test_plugins_load_only_when_allow_listed_and_failures_are_isolated(self):
        good = AdapterSpec("acme", "ACME simulator", False,
                           lambda ctx: FakeBackend(ctx.config.chamber_id))
        points = [_Point("acme", lambda: (lambda: good)),
                  _Point("broken", lambda: (_ for _ in ()).throw(ImportError("no module"))),
                  _Point("ignored", lambda: (lambda: good))]
        registry = AdapterRegistry()
        registry.load_plugins("acme,broken,missing", entry_points=points)
        keys = {s.key for s in registry.available()}
        self.assertIn("acme", keys)
        self.assertEqual(registry.get("acme").source, "plugin:acme")
        unavailable = {u.name: u.error for u in registry.unavailable()}
        self.assertIn("ImportError", unavailable["broken"])
        self.assertIn("not installed", unavailable["missing"])
        self.assertNotIn("ignored", unavailable)
        # Built-ins still work after a plugin failure.
        backend = registry.create("simulator", AdapterContext(ChamberConfig("s1", "fake")))
        self.assertTrue(backend.simulation_only)

    def test_no_allow_list_loads_nothing(self):
        registry = AdapterRegistry()
        registry.load_plugins("", entry_points=[_Point("acme", lambda: None)])
        self.assertEqual(len(registry.available()),
                         len(BUILT_IN_ADAPTERS) + len(BUNDLED_PLUGINS))

    def test_contract_violations_are_refused(self):
        class Incomplete:
            simulation_only = True

            def connect(self):
                pass

        registry = AdapterRegistry()
        registry.register(AdapterSpec("partial", "Partial", False, lambda ctx: Incomplete()))
        with self.assertRaisesRegex(ChamberSafetyError, "missing: disconnect"):
            registry.create("partial", AdapterContext(ChamberConfig("p1", "partial")))
        # A "simulator" that does not declare simulation_only is refused.
        registry.register(AdapterSpec("sneaky", "Sneaky", False,
                                      lambda ctx: FakePhysicalBackend("x1", "S")))
        with self.assertRaisesRegex(ChamberSafetyError, "simulation_only"):
            registry.create("sneaky", AdapterContext(ChamberConfig("x1", "sneaky")))
        # Physical adapters never run without an authorization.
        registry.register(physical_spec())
        with self.assertRaisesRegex(ChamberSafetyError, "needs a validated"):
            registry.create("fakehw", AdapterContext(ChamberConfig("h1", "fakehw")))
        # A crashing factory becomes a refusal, not a server crash.
        registry.register(AdapterSpec("crash", "Crash", False,
                                      lambda ctx: 1 / 0))
        with self.assertRaisesRegex(ChamberSafetyError, "ZeroDivisionError"):
            registry.create("crash", AdapterContext(ChamberConfig("c1", "crash")))


class AdapterDiscoveryTests(unittest.TestCase):
    """Discovery is a per-adapter hook, not a hard-coded manufacturer import."""

    def test_discovery_is_tagged_with_the_adapter_key_and_failures_are_isolated(self):
        registry = AdapterRegistry(specs=(), bundled=False)
        registry.register(AdapterSpec(
            "acme", "ACME", True, lambda ctx: None,
            discover=lambda network: [_Device("10.0.0.5", "A1")]))
        registry.register(AdapterSpec(
            "flaky", "Flaky", True, lambda ctx: None,
            discover=lambda network: (_ for _ in ()).throw(RuntimeError("down"))))
        found = registry.discover("10.0.0.0/24")
        self.assertEqual([(d.adapter_key, d.address, d.serial_number) for d in found],
                         [("acme", "10.0.0.5", "A1")])

    def test_all_failures_raise_and_no_offer_is_explicit(self):
        registry = AdapterRegistry(specs=(), bundled=False)
        with self.assertRaisesRegex(RuntimeError, "No installed chamber driver"):
            registry.discover(None)
        registry.register(AdapterSpec(
            "flaky", "Flaky", True, lambda ctx: None,
            discover=lambda network: (_ for _ in ()).throw(RuntimeError("down"))))
        with self.assertRaisesRegex(RuntimeError, "down"):
            registry.discover(None)

    def test_simulators_cannot_offer_discovery_and_plugins_keep_their_hook(self):
        with self.assertRaisesRegex(ChamberSafetyError, "Only hardware adapters"):
            AdapterSpec("sim", "Sim", False, lambda ctx: None, discover=lambda n: [])

        def hook(network):
            return [_Device("10.0.0.9", "P1")]

        spec = AdapterSpec("acme", "ACME", True, lambda ctx: None, discover=hook)
        registry = AdapterRegistry(specs=(), bundled=False)
        registry.load_plugins("acme", entry_points=[_Point("acme", lambda: spec)])
        self.assertIs(registry.get("acme").discover, hook)
        self.assertEqual(registry.get("acme").source, "plugin:acme")


class _Device:
    def __init__(self, address, serial_number):
        self.address, self.serial_number = address, serial_number


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_round_trip_and_private_mode(self):
        path = self.root / "chambers.json"
        entries = [ChamberSettings(chamber_type="simulator", chamber_id="a", label="A"),
                   physical_settings("hw-1", chamber_type="votsch")]
        save_catalog(entries, path)
        loaded, migrated = load_catalog(path, legacy_path=self.root / "none.json")
        self.assertFalse(migrated)
        self.assertEqual(loaded, entries)
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_legacy_physical_settings_are_migrated(self):
        legacy = self.root / "chamber_settings.json"
        from dataclasses import asdict
        legacy.write_text(json.dumps(asdict(physical_settings(chamber_type="votsch"))),
                          encoding="utf-8")
        loaded, migrated = load_catalog(self.root / "chambers.json", legacy_path=legacy)
        self.assertTrue(migrated)
        self.assertEqual(loaded[0].chamber_id, "hw-1")

    def test_corrupt_or_duplicate_catalogue_fails_closed(self):
        path = self.root / "chambers.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaisesRegex(ChamberSafetyError, "unreadable"):
            load_catalog(path)
        entry = ChamberSettings(chamber_type="simulator", chamber_id="a")
        with self.assertRaisesRegex(ChamberSafetyError, "Duplicate"):
            save_catalog([entry, entry], path)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.security = SecurityStore(self.root / "security")
        self.security.bootstrap_admin("admin_user", PASSWORD)
        self.admin = self.security.login("admin_user", PASSWORD)
        self.adapters = AdapterRegistry()
        self.adapters.register(physical_spec())
        self.adapters.register(physical_spec("unreachable", UnreachableBackend))
        self.adapters.register(AdapterSpec(
            "stubborn", "Never stops", False,
            lambda ctx: NeverStopsBackend(ctx.config.chamber_id)))
        # Production has one process-wide driver registry; use this one.
        default = patch("chamber_web.adapters.registry.default_adapter_registry",
                        return_value=self.adapters)
        default.start()
        self.addCleanup(default.stop)
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.registries: list[ChamberRegistry] = []

    def tearDown(self):
        for registry in self.registries:
            self.await_(registry.close_all())

    def await_(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def registry(self, env=None, policy=None) -> ChamberRegistry:
        registry = ChamberRegistry(
            security=self.security, deployment_policy=policy or DeploymentPolicy.from_env({}),
            process_env=env or {}, adapters=self.adapters,
            catalogue=self.root / "chambers.json",
            legacy_settings=self.root / "chamber_settings.json",
            runtime_options={"lease_directory": self.root / "leases",
                             "simulated_slew_c_per_s": 0.0,
                             "watchdog_root_provider": lambda: self.root / "watchdog"})
        self.registries.append(registry)
        self.await_(registry.start_all())
        return registry

    def add(self, registry, settings, password=PASSWORD):
        return self.await_(registry.add(self.admin.session, self.admin.csrf, password, settings))

    def test_default_simulator_then_live_add_of_two_independent_chambers(self):
        registry = self.registry()
        self.assertEqual([s.chamber_id for s in registry.slots()], ["demo-chamber"])
        sim = self.add(registry, ChamberSettings(chamber_type="simulator",
                                                 chamber_id="sim-2", label="Second"))
        hw = self.add(registry, physical_settings())
        self.assertTrue(sim.online and hw.online)
        self.assertTrue(registry.get("hw-1").is_physical)
        self.assertEqual(registry.get("hw-1").hil.expected_serial, "SN1")
        # Commands are routed per chamber: a setpoint on one leaves the other alone.
        one, two = registry.get("demo-chamber"), registry.get("sim-2")
        token = one.manager.claim_operator("demo-chamber", "op")
        one.manager.set_temperature("demo-chamber", 30.0, operator_token=token)
        self.assertEqual(one.manager.status("demo-chamber").setpoint_temperature_c, 30.0)
        self.assertNotEqual(two.manager.status("sim-2").setpoint_temperature_c, 30.0)
        # Persisted (the default simulator is materialized on first save).
        saved, _ = load_catalog(self.root / "chambers.json")
        self.assertEqual([e.chamber_id for e in saved], ["demo-chamber", "sim-2", "hw-1"])
        # After a restart the same three chambers come back from the catalogue.
        self.await_(registry.close_all())
        self.registries.remove(registry)
        again = self.registry()
        self.assertEqual({s.chamber_id: s.online for s in again.slots()},
                         {"demo-chamber": True, "sim-2": True, "hw-1": True})

    @staticmethod
    def lan_policy():
        import ipaddress
        from types import SimpleNamespace
        return SimpleNamespace(is_lan=True, is_lab=False, bind_host="192.168.50.2",
                               certfile="cert.pem", keyfile="key.pem",
                               client_networks=(ipaddress.ip_network("192.168.50.0/24"),))

    def test_lan_physical_chambers_allowed_by_default_and_admin_switch_is_live(self):
        registry = self.registry(policy=self.lan_policy())
        self.assertTrue(registry.lan_allowed and registry.lan_relevant)
        self.assertFalse(registry.lan_locked)
        self.assertTrue(self.add(registry, physical_settings()).online)
        # Admin turns it off: the next add is refused, nothing restarted.
        self.await_(registry.set_allow_lan(self.admin.session, self.admin.csrf,
                                           PASSWORD, False))
        self.assertFalse(registry.lan_allowed)
        with self.assertRaisesRegex(ChamberSafetyError, "Admin > Physical chambers over LAN"):
            self.add(registry, physical_settings("hw-2", "192.168.50.11", "SN2"))
        self.assertTrue(registry.get("hw-1") is not None)  # existing chamber stays
        # Wrong password changes nothing.
        with self.assertRaises(AuthorizationError):
            self.await_(registry.set_allow_lan(self.admin.session, self.admin.csrf,
                                               "wrong", True))
        self.assertFalse(registry.lan_allowed)
        # Turned back on: allowed again; the choice survives a restart.
        self.await_(registry.set_allow_lan(self.admin.session, self.admin.csrf,
                                           PASSWORD, True))
        self.assertTrue(self.add(registry, physical_settings("hw-2", "192.168.50.11",
                                                             "SN2")).online)
        self.await_(registry.set_allow_lan(self.admin.session, self.admin.csrf,
                                           PASSWORD, False))
        self.await_(registry.close_all())
        self.registries.remove(registry)
        self.assertFalse(self.registry(policy=self.lan_policy()).lan_allowed)

    def test_lan_env_zero_is_a_lock_the_admin_cannot_override(self):
        registry = self.registry({"CHAMBER_HIL_ALLOW_LAN": "0"}, policy=self.lan_policy())
        self.assertTrue(registry.lan_locked)
        self.assertFalse(registry.lan_allowed)
        with self.assertRaisesRegex(ChamberSafetyError, "CHAMBER_HIL_ALLOW_LAN=0"):
            self.await_(registry.set_allow_lan(self.admin.session, self.admin.csrf,
                                               PASSWORD, True))
        with self.assertRaisesRegex(ChamberSafetyError, "CHAMBER_HIL_ALLOW_LAN=0"):
            self.add(registry, physical_settings())

    def test_invalid_or_duplicate_chamber_is_refused_and_not_saved(self):
        registry = self.registry()
        for bad, message in (
            (replace(physical_settings(), address="8.8.8.8"), "private"),
            (replace(physical_settings(), person_present_acknowledged=False), "person"),
            (ChamberSettings(chamber_type="simulator", chamber_id="demo-chamber"), "already used"),
            (ChamberSettings(chamber_type="nope", chamber_id="x"), "Unsupported"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ChamberSafetyError, message):
                self.add(registry, bad)
        self.assertFalse((self.root / "chambers.json").exists())
        self.add(registry, physical_settings())
        with self.assertRaisesRegex(ChamberSafetyError, "address"):
            self.add(registry, physical_settings("hw-2", serial="SN2"))
        with self.assertRaisesRegex(ChamberSafetyError, "serial"):
            self.add(registry, physical_settings("hw-3", address="192.168.50.11"))

    def test_hardware_driver_with_wrong_serial_is_refused_and_isolated(self):
        registry = self.registry()
        self.adapters.register(AdapterSpec(
            "liar", "Wrong serial", True,
            lambda ctx: FakePhysicalBackend(ctx.config.chamber_id, "OTHER-SERIAL")))
        slot = self.add(registry, physical_settings(chamber_type="liar"))
        self.assertFalse(slot.online)
        self.assertIn("does not match", slot.error)
        self.assertTrue(registry.has("demo-chamber"))

    def test_plugin_hardware_chamber_is_controllable_only_with_its_own_backend_id(self):
        from chamber_web.domain.chamber import ChamberIdentity
        registry = self.registry()
        self.add(registry, physical_settings())
        manual = registry.get("hw-1").manual
        own = ChamberIdentity("hw-1", "fakehw", "TestCo", "HW-1", "SN1", False)
        self.assertTrue(manual._controllable(own))
        # Same serial reported by a different driver id is not this chamber.
        spoof = ChamberIdentity("hw-1", "votsch", "TestCo", "HW-1", "SN1", False)
        self.assertFalse(manual._controllable(spoof))
        wrong_serial = ChamberIdentity("hw-1", "fakehw", "TestCo", "HW-1", "SN2", False)
        self.assertFalse(manual._controllable(wrong_serial))

    def test_wrong_password_is_denied(self):
        registry = self.registry()
        with self.assertRaises((AuthenticationError, AuthorizationError)):
            self.add(registry, ChamberSettings(chamber_type="simulator", chamber_id="s"),
                     password="wrong-password-1")
        self.assertEqual(len(registry.slots()), 1)

    def test_unreachable_chamber_is_saved_offline_and_does_not_affect_others(self):
        registry = self.registry()
        slot = self.add(registry, physical_settings(chamber_type="unreachable"))
        self.assertFalse(slot.online)
        self.assertIn("no route", slot.error)
        self.assertTrue(registry.get("demo-chamber").dashboard.view().chamber_id)
        with self.assertRaisesRegex(ChamberSafetyError, "offline"):
            registry.get("hw-1")
        # Retry keeps it offline but never raises for the connection problem.
        again = self.await_(registry.retry(self.admin.session, self.admin.csrf, PASSWORD, "hw-1"))
        self.assertFalse(again.online)
        # Fixing the driver later brings it online without a restart.
        self.adapters._specs["unreachable"] = physical_spec("unreachable")
        again = self.await_(registry.retry(self.admin.session, self.admin.csrf, PASSWORD, "hw-1"))
        self.assertTrue(again.online)

    def test_broken_catalogue_entry_is_isolated_at_startup(self):
        save_catalog([ChamberSettings(chamber_type="simulator", chamber_id="good"),
                      ChamberSettings(chamber_type="uninstalled", chamber_id="bad")],
                     self.root / "chambers.json")
        registry = self.registry()
        states = {s.chamber_id: s.online for s in registry.slots()}
        self.assertEqual(states, {"good": True, "bad": False})
        self.assertIn("Unsupported", registry.slot("bad").error)

    def test_all_offline_catalogue_still_starts_on_the_labelled_simulator(self):
        save_catalog([physical_settings(chamber_type="unreachable")],
                     self.root / "chambers.json")
        registry = self.registry()
        states = {s.chamber_id: (s.online, s.source) for s in registry.slots()}
        self.assertEqual(states, {"hw-1": (False, "catalogue"),
                                  "demo-chamber": (True, "default")})
        self.assertEqual(registry.default_id(), "demo-chamber")
        self.assertFalse(registry.get("demo-chamber").is_physical)

    def test_remove_stops_verifies_and_forgets(self):
        registry = self.registry()
        self.add(registry, ChamberSettings(chamber_type="simulator", chamber_id="sim-2"))
        runtime = registry.get("sim-2")
        token = runtime.manager.claim_operator("sim-2", "op")
        runtime.manager.start("sim-2", operator_token=token)
        self.assertEqual(runtime.manager.status("sim-2").operation_state, OperationState.RUNNING)
        self.await_(registry.remove(self.admin.session, self.admin.csrf, PASSWORD, "sim-2"))
        self.assertFalse(registry.has("sim-2"))
        saved, _ = load_catalog(self.root / "chambers.json")
        self.assertEqual([e.chamber_id for e in saved], ["demo-chamber"])
        with self.assertRaisesRegex(ChamberSafetyError, "last one"):
            self.await_(registry.remove(self.admin.session, self.admin.csrf, PASSWORD,
                                     "demo-chamber"))

    def test_remove_is_refused_when_stop_is_not_verified_or_a_run_is_active(self):
        registry = self.registry()
        self.add(registry, ChamberSettings(chamber_type="stubborn", chamber_id="stuck"))
        runtime = registry.get("stuck")
        token = runtime.manager.claim_operator("stuck", "op")
        runtime.manager.start("stuck", operator_token=token)
        with self.assertRaisesRegex(ChamberSafetyError, "STOP (could not be verified|readback still indicates RUNNING)"):
            self.await_(registry.remove(self.admin.session, self.admin.csrf, PASSWORD, "stuck"))
        self.assertTrue(registry.has("stuck"))
        self.add(registry, ChamberSettings(chamber_type="simulator", chamber_id="busy"))
        with patch.object(registry.get("busy"), "profile_run_active", return_value=True), \
                self.assertRaisesRegex(ChamberSafetyError, "profile run is active"):
            self.await_(registry.remove(self.admin.session, self.admin.csrf, PASSWORD, "busy"))
        self.assertTrue(registry.has("busy"))

    def test_environment_chamber_is_pinned_and_invalid_environment_refuses_start(self):
        env = {"CHAMBER_HIL_ADDRESS": "8.8.8.8", "CHAMBER_HIL_EXPECTED_SERIAL": "SN",
               "CHAMBER_HIL_TEMP_MIN_C": "15", "CHAMBER_HIL_TEMP_MAX_C": "35",
               "CHAMBER_HIL_ACK": "SUPERVISED-PHYSICAL-HIL"}
        with self.assertRaisesRegex(ChamberSafetyError, "private"):
            ChamberRegistry(security=self.security,
                            deployment_policy=DeploymentPolicy.from_env({}),
                            process_env=env, adapters=self.adapters,
                            catalogue=self.root / "chambers.json",
                            legacy_settings=self.root / "chamber_settings.json",
                            runtime_options={"lease_directory": self.root / "leases"})

    def test_process_limit_is_enforced(self):
        registry = self.registry()
        with patch.dict(os.environ, {"CHAMBER_MAX_CHAMBERS": "1"}), \
                self.assertRaisesRegex(ChamberSafetyError, "At most 1"):
            self.add(registry, ChamberSettings(chamber_type="simulator", chamber_id="s2"))


class RuntimeIsolationTests(unittest.TestCase):
    def test_one_chamber_environment_never_leaks_into_another(self):
        from chamber_web.composition.chamber_runtime import chamber_environment
        process = {"CHAMBER_HIL_ADDRESS": "192.168.1.2", "CHAMBER_LAB_MODE": "x",
                   "CHAMBER_HIL_ALLOW_LAN": "1", "CHAMBER_PORT": "8080",
                   "CHAMBER_HIL_PIN": "12345678", "CHAMBER_HIL_RUN_TESTS": "1"}
        merged = chamber_environment(process, {"CHAMBER_HIL_ADDRESS": "192.168.1.9"})
        self.assertEqual(merged["CHAMBER_HIL_ADDRESS"], "192.168.1.9")
        self.assertNotIn("CHAMBER_LAB_MODE", merged)
        self.assertEqual(merged["CHAMBER_HIL_ALLOW_LAN"], "1")
        self.assertEqual(merged["CHAMBER_PORT"], "8080")
        # Deployment-wide test admission is shared, never per chamber.
        self.assertEqual(merged["CHAMBER_HIL_PIN"], "12345678")
        self.assertEqual(merged["CHAMBER_HIL_RUN_TESTS"], "1")


if __name__ == "__main__":
    unittest.main()
