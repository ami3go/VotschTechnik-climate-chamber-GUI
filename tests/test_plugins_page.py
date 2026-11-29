"""Plugins page (Phase 1) data and registry metadata. Simulation only."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from chamber_web.adapters.fake import FakeBackend
from chamber_web.adapters.registry import (
    AdapterRegistry,
    AdapterSpec,
    installed_entry_points,
)
from chamber_web.pages.plugins import plugin_rows

COMMIT = "a" * 40


class _Dist:
    def __init__(self, name, version, direct_url=None):
        self.metadata = {"Name": name}
        self.version = version
        self._direct_url = direct_url

    def read_text(self, filename):
        return self._direct_url if filename == "direct_url.json" else None


class _Point:
    def __init__(self, name, loader, dist=None, value="pkg.mod:spec"):
        self.name, self._loader, self.dist, self.value = name, loader, dist, value

    def load(self):
        return self._loader()


def _sim_spec(key="acme", **extra):
    return AdapterSpec(key, "ACME", False, lambda ctx: FakeBackend(ctx.config.chamber_id),
                       **extra)


class RegistryMetadataTests(unittest.TestCase):
    def test_entry_point_metadata_comes_from_the_installed_distribution(self):
        dist = _Dist("acme-adapter", "2.1.0",
                     json.dumps({"url": "https://x", "vcs_info": {"vcs": "git",
                                                                  "commit_id": COMMIT}}))
        # The plugin's own claims are ignored in favour of installed metadata.
        spec = _sim_spec(package="lies", version="99", commit="b" * 40)
        registry = AdapterRegistry(specs=(), bundled=False)
        registry.load_plugins("acme", entry_points=[_Point("acme", lambda: spec, dist)])
        loaded = registry.get("acme")
        self.assertEqual((loaded.package, loaded.version, loaded.commit),
                         ("acme-adapter", "2.1.0", COMMIT))

    def test_missing_or_malformed_metadata_is_blank_not_fatal(self):
        bad = _Dist("acme-adapter", "1.0", "{not json")
        registry = AdapterRegistry(specs=(), bundled=False)
        registry.load_plugins("acme,beta", entry_points=[
            _Point("acme", lambda: _sim_spec(), bad),
            _Point("beta", lambda: _sim_spec("beta"), None)])
        self.assertEqual(registry.get("acme").commit, "")
        self.assertEqual(registry.get("beta").version, "")
        self.assertEqual(registry.unavailable(), ())

    def test_bundled_votsch_reports_its_package_and_driver(self):
        spec = AdapterRegistry().get("votsch")
        self.assertEqual(spec.package, "chamber-adapter-votsch")
        self.assertTrue(spec.version)
        self.assertEqual(spec.driver_distribution, "VotschTechnikClimateChamber")

    def test_installed_entry_points_are_listed_without_loading(self):
        def explode():
            raise AssertionError("imported")
        found = installed_entry_points([_Point("zeta", explode, _Dist("zeta-pkg", "0.3"))])
        self.assertEqual([(p.name, p.package, p.version) for p in found],
                         [("zeta", "zeta-pkg", "0.3")])


class PluginRowsTests(unittest.TestCase):
    def test_rows_cover_loaded_unavailable_and_disabled_plugins(self):
        registry = AdapterRegistry()
        registry.load_plugins("broken", entry_points=[
            _Point("broken", lambda: (_ for _ in ()).throw(ImportError("no module")))])
        slots = [SimpleNamespace(adapter_key="simulator", chamber_id="demo", label="Demo",
                                 online=True),
                 SimpleNamespace(adapter_key="broken", chamber_id="rig", label="Rig",
                                 online=False)]
        disabled = [_Point("zeta", lambda: None, _Dist("zeta-pkg", "0.3")),
                    _Point("broken", lambda: None, _Dist("broken-pkg", "1.0"))]
        rows = {row.key: row for row in plugin_rows(registry, slots, entry_points=disabled)}

        self.assertEqual(rows["simulator"].status, "loaded")
        self.assertEqual([c.chamber_id for c in rows["simulator"].chambers], ["demo"])
        self.assertEqual(rows["votsch"].kind, "hardware")
        self.assertTrue(rows["votsch"].discovery)
        self.assertTrue(rows["votsch"].driver)
        self.assertEqual(rows["broken"].status, "unavailable")
        self.assertIn("ImportError", rows["broken"].error)
        self.assertEqual([c.online for c in rows["broken"].chambers], [False])
        self.assertEqual(rows["zeta"].status, "installed, disabled")
        self.assertEqual(rows["zeta"].version, "0.3")
