"""Check-only plugin update discovery. No network: every fetch is faked."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from chamber_web import plugin_updates as pu

ROOT = Path(__file__).resolve().parents[1]
PIN = "d" * 40
UPSTREAM = "e" * 40


def _index(**plugins):
    return json.dumps({"schema": 1, "plugins": plugins}).encode()


def _fetcher(index: bytes, upstream: str = UPSTREAM, calls=None):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        if url == pu.DRIVER_UPSTREAM_URL:
            return json.dumps({"sha": upstream}).encode()
        return index
    return fetch


@pytest.fixture
def requirements(tmp_path):
    path = tmp_path / "requirements-hardware.txt"
    path.write_text(f"VotschTechnikClimateChamber @ git+https://x/y.git@{PIN}\n")
    return path


def test_reports_available_current_newer_and_unlisted(requirements):
    index = _index(votsch={"version": "1.2.0", "notes": "fix"},
                   automotive={"version": "1.0.0"}, other={"version": "0.9"})
    report = pu.check_updates(
        [("votsch", "driver adapter", "1.0.0"), ("automotive", "profile library", "1.0"),
         ("other", "profile library", "1.0"), ("simulator", "driver adapter", "")],
        source="https://example.invalid/index.json", fetch=_fetcher(index),
        driver_installed=PIN, requirements=requirements)
    states = {p.key: (p.state, p.latest) for p in report.plugins}
    assert states == {"votsch": ("update available", "1.2.0"),
                      "automotive": ("up to date", "1.0.0"),
                      "other": ("newer than index", "0.9"),
                      "simulator": ("not in index", "")}
    assert report.updates_available == 1
    assert report.driver.upstream == UPSTREAM
    assert "not reviewed" in report.driver.state
    assert report.errors == ()


def test_driver_mismatch_with_the_pin_is_flagged(requirements):
    report = pu.check_updates([], source="https://example.invalid/i.json",
                              fetch=_fetcher(_index(), upstream=PIN),
                              driver_installed="b" * 40, requirements=requirements)
    assert report.driver.pinned == PIN
    assert "differs from the reviewed pin" in report.driver.state


def test_network_failure_is_reported_not_raised(requirements):
    def offline(url):
        raise pu.UpdateCheckError(f"Could not reach {url}: offline")
    report = pu.check_updates([("votsch", "driver adapter", "1.0.0")],
                              source="https://example.invalid/i.json", fetch=offline,
                              driver_installed=PIN, requirements=requirements)
    assert report.plugins[0].state == "not in index"
    assert len(report.errors) == 2 and all("offline" in e for e in report.errors)


def test_local_index_file_works_offline_and_skips_upstream(tmp_path, requirements):
    path = tmp_path / "index.json"
    path.write_bytes(_index(votsch={"version": "2.0"}))
    calls = []
    report = pu.check_updates([("votsch", "driver adapter", "1.0.0")], source=str(path),
                              fetch=_fetcher(b"", calls=calls), driver_installed=PIN,
                              requirements=requirements)
    assert report.plugins[0].state == "update available"
    assert calls == []          # nothing leaves the machine
    assert report.driver.upstream == ""


def test_switched_off(monkeypatch):
    monkeypatch.setenv(pu.UPDATE_INDEX_ENV, "off")
    assert pu.update_source() is None
    report = pu.check_updates([], source=None, check_driver=False)
    assert "switched off" in report.errors[0]
    monkeypatch.delenv(pu.UPDATE_INDEX_ENV)
    assert pu.update_source() == pu.DEFAULT_INDEX_URL


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"schema": 2, "plugins": {}}',
                                 b'{"schema": 1, "plugins": {"Bad Key": {"version": "1"}}}',
                                 b'{"schema": 1, "plugins": {"x": {"version": "1.0-evil"}}}'])
def test_malformed_index_is_refused(raw):
    with pytest.raises(pu.UpdateCheckError):
        pu.parse_index(raw)


def test_only_https_is_fetched():
    with pytest.raises(pu.UpdateCheckError, match="https"):
        pu._fetch_https("http://example.invalid/index.json")


def test_version_comparison():
    assert pu.compare_versions("1.0", "1.0.0") == 0
    assert pu.compare_versions("1.9.0", "1.10.0") == -1
    assert pu.compare_versions("2.0", "1.99") == 1
    assert pu.compare_versions("1.0rc1", "1.0") is None


def test_published_index_matches_the_bundled_packages():
    index = pu.parse_index((ROOT / "plugins" / "index.json").read_bytes())
    packages = {"votsch": "plugins/votsch/chamber_adapter_votsch/__init__.py",
                "automotive": "plugins/automotive_standards/chamber_library_automotive/"
                              "__init__.py"}
    for key, init in packages.items():
        version = re.search(r'__version__ = "([^"]+)"', (ROOT / init).read_text()).group(1)
        assert index[key]["version"] == version, f"bump plugins/index.json for {key}"
