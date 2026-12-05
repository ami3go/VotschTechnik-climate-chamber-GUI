"""Hardware tests verify the operator PIN in the REAL home despite $HOME isolation.

Software only: PINs here are issued into temporary directories, never the
operator's state. Regression for "HIL PIN state directory is unavailable",
which made every tests/hardware run fail closed with a valid PIN.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import _hil_real_home
from chamber_web.hil import pin as pin_module
from chamber_web.hil.pin import HilPinError, issue_pin

sys.path.insert(0, str(Path(__file__).resolve().parent / "hardware"))
import hil_support  # noqa: E402


def test_real_home_was_captured_before_isolation():
    assert _hil_real_home.REAL_HOME
    # The suite runs with an isolated $HOME, so the two must differ.
    assert str(Path.home()) != _hil_real_home.REAL_HOME


def test_real_path_matches_the_pin_module_layout(monkeypatch):
    monkeypatch.setenv("HOME", _hil_real_home.REAL_HOME)
    monkeypatch.setenv("USERPROFILE", _hil_real_home.REAL_HOME)  # Windows
    assert hil_support.real_pin_state_path() == pin_module.state_path()


@pytest.fixture
def real_home(tmp_path, monkeypatch):
    """A stand-in 'real home' that is NOT the isolated $HOME."""
    home = tmp_path / "operator-home"
    monkeypatch.setattr(_hil_real_home, "REAL_HOME", str(home))
    return home


def test_valid_pin_in_real_home_is_accepted_while_home_is_isolated(real_home):
    pin, _ = issue_pin(path=hil_support.real_pin_state_path())
    hil_support.require_operator_pin({"CHAMBER_HIL_PIN": pin})
    # The isolated $HOME has no PIN state, so the plain check still fails closed.
    with pytest.raises(HilPinError):
        pin_module.require_hil_pin({"CHAMBER_HIL_PIN": pin})


def test_wrong_missing_and_malformed_pins_are_refused(real_home):
    pin, _ = issue_pin(path=hil_support.real_pin_state_path())
    wrong = f"{(int(pin) + 1) % 10**8:08d}"
    for env in ({}, {"CHAMBER_HIL_PIN": wrong}, {"CHAMBER_HIL_PIN": "123"},
                {"CHAMBER_HIL_PIN": pin + "0"}):
        with pytest.raises(HilPinError):
            hil_support.require_operator_pin(env)


def test_expired_pin_is_refused(real_home):
    long_ago = datetime.now(timezone.utc) - timedelta(days=3)
    pin, _ = issue_pin(path=hil_support.real_pin_state_path(), now=long_ago)
    with pytest.raises(HilPinError, match="expired"):
        hil_support.require_operator_pin({"CHAMBER_HIL_PIN": pin})


def test_no_pin_state_or_no_captured_home_is_refused(real_home, monkeypatch):
    with pytest.raises(HilPinError):
        hil_support.require_operator_pin({"CHAMBER_HIL_PIN": "12345678"})
    monkeypatch.setattr(_hil_real_home, "REAL_HOME", None)
    with pytest.raises(HilPinError, match="not captured"):
        hil_support.require_operator_pin({"CHAMBER_HIL_PIN": "12345678"})


def test_hardware_gate_still_skips_without_opt_in(monkeypatch):
    monkeypatch.delenv("CHAMBER_HIL_RUN_TESTS", raising=False)
    assert hil_support.authorization() == (
        None, "set CHAMBER_HIL_RUN_TESTS=1 to run real-hardware tests")
