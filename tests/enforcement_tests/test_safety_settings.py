"""A malformed safety cap fails loudly; it never falls back to the default."""

from __future__ import annotations

import pytest

from enforcement import EnforcementCore
from enforcement.circuit_breaker import CircuitBreaker
from enforcement.errors import MalformedSafetySetting
from enforcement.limits import check_per_order_limit

SETTINGS = ["SSG_MAX_ORDER_USD", "SSG_MAX_DAILY_USD", "SSG_CIRCUIT_THRESHOLD", "SSG_CIRCUIT_COOLDOWN_S"]


@pytest.mark.parametrize("name", SETTINGS)
@pytest.mark.parametrize("raw", ["5OO", "nan", "inf", "-1"])
def test_a_malformed_safety_setting_stops_the_core_from_starting(monkeypatch, tmp_path, name, raw):
    monkeypatch.setenv("SSG_STATE_DIR", str(tmp_path))
    monkeypatch.setenv(name, raw)
    with pytest.raises(MalformedSafetySetting, match=name):
        EnforcementCore.from_default_paths()


def test_a_cap_made_malformed_after_start_refuses_the_order(monkeypatch):
    # Read at gate time too, so the default never stands in for a typo.
    monkeypatch.setenv("SSG_MAX_ORDER_USD", "one hundred")
    with pytest.raises(MalformedSafetySetting):
        check_per_order_limit(10.0)


def test_a_fractional_breaker_threshold_is_malformed(monkeypatch):
    monkeypatch.setenv("SSG_CIRCUIT_THRESHOLD", "2.5")
    with pytest.raises(MalformedSafetySetting):
        CircuitBreaker()


def test_unset_and_valid_settings_start(monkeypatch, tmp_path):
    monkeypatch.setenv("SSG_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SSG_MAX_ORDER_USD", "250")
    monkeypatch.delenv("SSG_MAX_DAILY_USD", raising=False)
    monkeypatch.setenv("SSG_CIRCUIT_THRESHOLD", " ")
    core = EnforcementCore.from_default_paths()
    assert core.breaker.threshold == 3
