"""Administrator-saved chamber settings: validation, persistence and precedence.

No physical hardware is contacted; settings only take effect at server start.
"""
from __future__ import annotations

import ast
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from chamber_web.domain.chamber import ChamberSafetyError
from chamber_web.hil.chamber_settings import (
    ChamberSettings, effective_hil_environment, load_settings, save_settings,
)
from chamber_web.hil.lab_mode import (
    LAB_ACKNOWLEDGEMENT, OPERATIONAL_ACKNOWLEDGEMENT, lab_mode_from_env,
)
from chamber_web.hil.physical import ACKNOWLEDGEMENT, hil_authorization_from_env
from chamber_web.security.auth import AuthorizationError, Role, SecurityStore

PHYSICAL = ChamberSettings(
    chamber_type="votsch", chamber_id="lab-1", address="192.168.10.20",
    expected_serial="ABC123", temperature_min_c=15.0, temperature_max_c=35.0,
    person_present_acknowledged=True,
)


class ChamberSettingsTests(unittest.TestCase):
    PASSWORD = "StrongAdminPassword#1"

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.path = self.root / "chamber_settings.json"
        self.store = SecurityStore(self.root / "security")
        self.store.bootstrap_admin("admin_user", self.PASSWORD)
        self.admin = self.store.login("admin_user", self.PASSWORD)

    def save(self, settings=PHYSICAL, password=PASSWORD, tokens=None):
        tokens = tokens or self.admin
        return save_settings(self.store, tokens.session, tokens.csrf, password,
                             settings, path=self.path)

    def test_saved_physical_settings_produce_hil_authorization(self):
        stored = self.save()
        self.assertEqual(stored.saved_by, "admin_user")
        self.assertEqual(load_settings(self.path), stored)
        env, source = effective_hil_environment({}, self.path)
        self.assertEqual(source, "chamber settings")
        hil = hil_authorization_from_env(env)
        self.assertEqual((hil.chamber_id, hil.address, hil.expected_serial),
                         ("lab-1", "192.168.10.20", "ABC123"))
        self.assertEqual((hil.temperature_min_c, hil.temperature_max_c), (15.0, 35.0))
        actions = [row for row in self.store.audit_records()
                   if "chamber.settings.save" in row]
        self.assertTrue(actions)

    def test_main_composes_h02_from_effective_settings_environment(self):
        """Saved H02 fields must reach the runtime, not only CHAMBER_HIL fields.

        MC-03/MC-04: composition moved from main.py into the per-chamber
        runtime; the same chamber environment must feed every rule.
        """
        root = Path(__file__).resolve().parents[1] / "chamber_web" / "composition"
        runtime_tree = ast.parse((root / "chamber_runtime.py").read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(runtime_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"supervised_runtime_from_env", "hil_authorization_from_env",
                                 "lab_mode_from_env"}
        ]
        self.assertEqual(sorted(c.func.id for c in calls), [
            "hil_authorization_from_env", "lab_mode_from_env",
            "supervised_runtime_from_env"])
        for call in calls:
            self.assertIsInstance(call.args[0], ast.Name)
            self.assertEqual(call.args[0].id, "env")
        registry = (root / "chamber_registry.py").read_text(encoding="utf-8")
        self.assertIn("settings.h02_environment()", registry)
        self.assertIn("effective_hil_environment(self._process_env", registry)

    def test_saved_lab_mode_enables_unattended_physical_profiles(self):
        settings = replace(PHYSICAL, person_present_acknowledged=False, lab_mode=True)
        stored = self.save(settings)
        self.assertTrue(stored.lab_mode)
        env, source = effective_hil_environment({}, self.path)
        self.assertEqual(source, "chamber settings")
        self.assertEqual(env["CHAMBER_LAB_MODE"], LAB_ACKNOWLEDGEMENT)
        self.assertEqual(env["CHAMBER_HIL_ACK"], ACKNOWLEDGEMENT)
        lab = lab_mode_from_env(env, hil_present=True)
        self.assertIsNotNone(lab)
        self.assertTrue(lab.gradients)
        self.assertIsNotNone(hil_authorization_from_env(env))

    def test_saved_operational_mode_requires_independent_supervisor(self):
        settings = replace(PHYSICAL, person_present_acknowledged=False,
                           operational_mode=True)
        saved = self.save(settings)
        self.assertTrue(load_settings(self.path).operational_mode)
        self.assertTrue(saved.operational_mode)
        self.assertTrue(any("mode=operational" in row[4] for row in self.store.audit_records()))
        env, source = effective_hil_environment({}, self.path)
        self.assertEqual(source, "chamber settings")
        self.assertEqual(env["CHAMBER_OPERATIONAL_MODE"], OPERATIONAL_ACKNOWLEDGEMENT)
        self.assertNotIn("CHAMBER_LAB_MODE", env)
        self.assertEqual(env["CHAMBER_HIL_ACK"], ACKNOWLEDGEMENT)
        self.assertIsNotNone(hil_authorization_from_env(env))
        operational = lab_mode_from_env(env, hil_present=True)
        self.assertTrue(operational.independent_watchdog)
        self.assertFalse(operational.gradients)

    def test_operational_mode_refuses_conflicts_and_simulator(self):
        for invalid in (
            replace(PHYSICAL, lab_mode=True, operational_mode=True),
            ChamberSettings(operational_mode=True),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ChamberSafetyError):
                self.save(invalid)
        self.assertFalse(self.path.exists())

    def test_lab_mode_ignores_legacy_h02_configuration(self):
        settings = replace(PHYSICAL, lab_mode=True, h02_permit_file="/old/permit.json",
                           h02_trusted_key="old-key", h02_witness="old-witness")
        self.assertEqual(settings.h02_environment(), {})
        env = {**settings.hil_environment(), **settings.lab_environment()}
        self.assertNotIn("CHAMBER_H02_PERMIT_FILE", env)
        self.assertIsNotNone(lab_mode_from_env(env, hil_present=True))

    def test_lab_mode_requires_a_physical_chamber(self):
        with self.assertRaises(ChamberSafetyError):
            self.save(ChamberSettings(lab_mode=True))
        self.assertFalse(self.path.exists())

    def test_simulator_and_missing_file_stay_simulated(self):
        self.assertEqual(effective_hil_environment({}, self.path), ({}, "default"))
        self.save(ChamberSettings())
        env, source = effective_hil_environment({}, self.path)
        self.assertIsNone(hil_authorization_from_env(env))
        self.assertEqual(source, "default")


    def test_votsch_docker_simulator_is_non_hil_and_persists_driver_endpoint(self):
        settings = ChamberSettings(
            chamber_type="votsch-simulator", chamber_id="sim-votsch",
            address="127.0.0.1", simulator_port=2049,
            temperature_min_c=-40.0, temperature_max_c=130.0,
        )
        self.assertTrue(settings.is_simulated)
        self.assertEqual(settings.hil_environment(), {})
        self.assertEqual(settings.adapter_environment(), {
            "CHAMBER_SIMULATOR_HOST": "127.0.0.1",
            "CHAMBER_SIMULATOR_PORT": "2049",
            "CHAMBER_SIMULATOR_TEMP_MIN_C": "-40.0",
            "CHAMBER_SIMULATOR_TEMP_MAX_C": "130.0",
        })
        saved = self.save(settings)
        loaded = load_settings(self.path)
        self.assertEqual(loaded.chamber_type, "votsch-simulator")
        self.assertEqual(loaded.simulator_port, 2049)
        self.assertEqual(loaded.address, "127.0.0.1")
        self.assertEqual(effective_hil_environment({}, self.path), ({}, "chamber settings"))
        self.assertEqual(saved, loaded)

    def test_votsch_simulator_rejects_invalid_endpoint_and_limits(self):
        valid = ChamberSettings(
            chamber_type="votsch-simulator", chamber_id="sim-votsch",
            address="127.0.0.1", simulator_port=2049,
            temperature_min_c=-40.0, temperature_max_c=130.0,
        )
        for invalid in (
            replace(valid, address="http://127.0.0.1"),
            replace(valid, address=""),
            replace(valid, simulator_port=0),
            replace(valid, simulator_port=True),
            replace(valid, temperature_min_c=-41.0),
            replace(valid, temperature_max_c=131.0),
            replace(valid, temperature_min_c=130.0, temperature_max_c=130.0),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ChamberSafetyError):
                self.save(invalid)
        self.assertFalse(self.path.exists())

    def test_environment_overrides_saved_settings(self):
        self.save()
        env = {"CHAMBER_HIL_ADDRESS": "10.0.0.5"}
        self.assertEqual(effective_hil_environment(env, self.path), (env, "environment"))

    def test_launch_rules_rejected_before_writing(self):
        for bad in (
            replace(PHYSICAL, address="8.8.8.8"),
            replace(PHYSICAL, address="127.0.0.1"),
            replace(PHYSICAL, expected_serial=""),
            replace(PHYSICAL, temperature_min_c=-41.0, temperature_max_c=60.0),
            replace(PHYSICAL, temperature_max_c=10.0),
            replace(PHYSICAL, person_present_acknowledged=False),
            replace(PHYSICAL, chamber_id="bad id"),
            replace(PHYSICAL, chamber_type="other"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ChamberSafetyError):
                self.save(bad)
        self.assertFalse(self.path.exists())

    def test_unattended_physical_error_names_operational_mode(self):
        with self.assertRaisesRegex(ChamberSafetyError, "operational"):
            self.save(replace(PHYSICAL, person_present_acknowledged=False))

    def test_requires_admin_password_and_role(self):
        with self.assertRaises(AuthorizationError):
            self.save(password="wrong-password-123")
        self.store.create_user(self.admin.session, self.admin.csrf, "operator_user",
                               "OperatorPassword#1", Role.OPERATOR)
        operator = self.store.login("operator_user", "OperatorPassword#1")
        with self.assertRaises(AuthorizationError):
            self.save(password="OperatorPassword#1", tokens=operator)
        self.assertFalse(self.path.exists())

    def test_factory_credentials_warn_only_and_physical_settings_can_be_saved(self):
        store = SecurityStore(self.root / "factory")
        store.provision_factory_admin()
        admin = store.login("admin", "admin")
        saved = save_settings(store, admin.session, admin.csrf, "admin",
                              PHYSICAL, path=self.path)
        self.assertEqual(load_settings(self.path), saved)
        self.assertEqual(store.factory_credentials_active(), (True, True))
        self.assertIsNotNone(hil_authorization_from_env(
            effective_hil_environment({}, self.path)[0]))
        self.assertTrue(any("chamber.settings.save" in row
                            for row in store.audit_records()))
        with self.assertRaises(AuthorizationError):
            save_settings(store, admin.session, admin.csrf,
                          "wrong-password", PHYSICAL, path=self.path)
        store.change_password(admin.session, admin.csrf, "admin", "NewPassword#123")
        restarted = SecurityStore(self.root / "factory")
        self.assertEqual(restarted.factory_credentials_active(), (False, True))
        renewed = restarted.login("admin", "NewPassword#123")
        saved = save_settings(restarted, renewed.session, renewed.csrf,
                              "NewPassword#123", PHYSICAL, path=self.path)
        self.assertEqual(load_settings(self.path), saved)

    def test_corrupt_or_tampered_file_fails_closed(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ChamberSafetyError):
            effective_hil_environment({}, self.path)
        data = {"chamber_type": "votsch", "chamber_id": "lab-1", "address": "192.168.1.2",
                "expected_serial": "X1", "temperature_min_c": 15, "temperature_max_c": 35,
                "person_present_acknowledged": "yes"}
        self.path.write_text(json.dumps(data), encoding="utf-8")
        env, _ = effective_hil_environment({}, self.path)
        # A non-boolean acknowledgement is never treated as the HIL ACK.
        self.assertNotEqual(env.get("CHAMBER_HIL_ACK"), ACKNOWLEDGEMENT)
        with self.assertRaises(ChamberSafetyError):
            hil_authorization_from_env(env)


if __name__ == "__main__":
    unittest.main()
