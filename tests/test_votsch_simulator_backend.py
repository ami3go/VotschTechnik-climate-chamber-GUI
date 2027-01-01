"""Software-only tests for the explicit driver-backed Vötsch simulator adapter."""
import unittest

from chamber_web.domain.chamber import (
    ChamberIdentityMismatch, ChamberSafetyError, UnsupportedCapability,
)
from chamber_web.adapters.registry import default_adapter_registry

default_adapter_registry()  # register bundled plugin import paths for this test module
from chamber_adapter_votsch.backend import VotschSimulatorBackend


class FakeSimulatorDriver:
    test_system_type = "SIMULATED LABEVENT (SOFTWARE SIMULATOR)"
    serial_number = "SIM-SIMPAC-0001"
    number_of_digital_outputs = 2

    def __init__(self, *, model=None, serial=None):
        if model is not None:
            self.test_system_type = model
        if serial is not None:
            self.serial_number = serial
        self.temperature_measured = 25.0
        self.temperature_set_point = 25.0
        self.gradient_up = 2.0
        self.gradient_down = 2.0
        self.is_running = False
        self.outputs = {1: False, 2: False}
        self.disconnected = False

    def digital_output_name(self, number):
        return {1: "Chamber run", 2: "Cooling fan"}[number]

    def read_digital_output(self, number):
        return self.outputs[number]

    def set_digital_output(self, number, value):
        self.outputs[number] = bool(value)

    def start(self):
        self.is_running = True

    def stop(self):
        self.is_running = False

    def disconnect(self):
        self.disconnected = True


class VotschSimulatorBackendTests(unittest.TestCase):
    def make_backend(self, driver, **kwargs):
        return VotschSimulatorBackend(
            "sim-1", "127.0.0.1", port=2049,
            driver_factory=lambda: driver, **kwargs,
        )

    def test_driver_identity_and_all_supported_controls(self):
        driver = FakeSimulatorDriver()
        backend = self.make_backend(driver)
        self.assertTrue(backend.simulation_only)
        self.assertFalse(backend.physical_authorized)
        backend.connect()
        identity = backend.identify()
        self.assertTrue(identity.is_simulation)
        self.assertEqual(identity.backend_id, "votsch-simulator")
        self.assertEqual(identity.serial_number, "SIM-SIMPAC-0001")

        capabilities = backend.capabilities()
        self.assertEqual((capabilities.temperature_min_c, capabilities.temperature_max_c),
                         (-40.0, 130.0))
        self.assertEqual(capabilities.digital_outputs,
                         ((1, "Chamber run"), (2, "Cooling fan")))
        self.assertTrue(capabilities.supports_ramp_up)
        self.assertTrue(capabilities.supports_ramp_down)

        backend.set_temperature(31.5)
        self.assertEqual(driver.temperature_set_point, 31.5)
        backend.set_ramp_up(1.5)
        backend.set_ramp_down(1.25)
        self.assertEqual((driver.gradient_up, driver.gradient_down), (1.5, 1.25))
        backend.set_digital_output(2, True)
        self.assertTrue(backend.read_digital_output(2))
        backend.start()
        self.assertTrue(driver.is_running)
        self.assertEqual(backend.read_status().measured_temperature_c, 25.0)
        backend.stop()
        self.assertFalse(driver.is_running)
        backend.disconnect()
        self.assertTrue(driver.disconnected)

    def test_refuses_a_physical_identity_without_control_fallback(self):
        driver = FakeSimulatorDriver(model="Vötsch Controller", serial="REAL-123")
        backend = self.make_backend(driver)
        with self.assertRaisesRegex(ChamberIdentityMismatch, "physical chamber connections are refused"):
            backend.connect()
        self.assertTrue(driver.disconnected)
        self.assertFalse(backend.physical_authorized)

    def test_refuses_identity_change_after_connection(self):
        driver = FakeSimulatorDriver()
        backend = self.make_backend(driver)
        backend.connect()
        driver.serial_number = "REAL-CHAMBER-1"
        with self.assertRaises(ChamberIdentityMismatch):
            backend.identify()
        backend.disconnect()

    def test_refuses_outputs_not_reported_by_driver(self):
        driver = FakeSimulatorDriver()
        backend = self.make_backend(driver)
        backend.connect()
        with self.assertRaises(UnsupportedCapability):
            backend.set_digital_output(3, True)
        backend.disconnect()

    def test_rejects_invalid_endpoint_and_temperature_envelope(self):
        for kwargs in (
            {"host": ""},
            {"port": 0},
            {"temperature_min_c": 131.0, "temperature_max_c": 130.0},
            {"temperature_min_c": -41.0, "temperature_max_c": 100.0},
        ):
            with self.subTest(kwargs=kwargs):
                values = {"host": "127.0.0.1", "port": 2049,
                          "temperature_min_c": -40.0, "temperature_max_c": 130.0}
                values.update(kwargs)
                host = values.pop("host")
                with self.assertRaises(ChamberSafetyError):
                    VotschSimulatorBackend("sim-1", host,
                                           driver_factory=FakeSimulatorDriver,
                                           **values)


if __name__ == "__main__":
    unittest.main()
