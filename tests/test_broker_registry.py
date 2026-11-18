"""Tests for the single-source-of-truth broker registry (ADR 0004).

These three properties are impossible to assert against the old five-registry
layout — they are the whole point of the registry:

1. consistency  — every spec resolves to real callables; flags are coherent
2. parity       — the registry faithfully mirrors the registries it replaces
3. isolation    — importing the registry imports no broker SDK
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from brokers import registry

SRC = Path(__file__).resolve().parents[1] / "src"


# --- 1. Consistency --------------------------------------------------------


def test_keys_match_spec_names():
    for name, spec in registry.BROKERS.items():
        assert name == spec.name


def test_every_spec_resolves_to_callables():
    """Every lazy ref resolves to a callable. Catches symbol typos in CI."""
    for spec in registry.all_specs():
        assert callable(registry.resolve_trade(spec.name)), spec.name
        assert callable(registry.resolve_holdings(spec.name)), spec.name
        assert callable(registry.resolve_session_getter(spec.name)), spec.name
        v = registry.resolve_validate(spec.name)
        assert v is None or callable(v), spec.name


def test_validate_presence_matches_spec():
    """resolve_validate returns None exactly when the spec declares no validate."""
    for spec in registry.all_specs():
        resolved = registry.resolve_validate(spec.name)
        if spec.validate is None:
            assert resolved is None, spec.name
        else:
            assert callable(resolved), spec.name


def test_enabled_subset_of_all():
    assert set(registry.enabled_names()) <= set(registry.all_names())
    assert registry.enabled_names() == [
        s.name for s in registry.all_specs() if s.enabled
    ]


def _violates_account_flag_invariant(spec: registry.BrokerSpec) -> bool:
    """The ADR 0007 invariant, one-directional by design.

    multi_account=True makes the engine send one leg per account; if the trade
    fn is still account-blind it ALSO fans out internally, so N accounts become
    N**2 live orders. The reverse pairing is safe and is the state a broker
    occupies between migration steps.
    """
    return spec.multi_account and not spec.account_scoped_trade


def test_multi_account_implies_account_scoped_trade():
    """ADR 0007's invariant, promoted from a prose warning on BrokerSpec.

    `multi_account=True` makes the engine send one leg per account. If the
    trade fn is still account-blind it ALSO fans out internally, so N accounts
    become N**2 live orders. The two flags must move together, in one commit.
    """
    for spec in registry.all_specs():
        assert not _violates_account_flag_invariant(spec), (
            f"{spec.name}: multi_account=True with account_scoped_trade=False "
            "multiplies live orders N -> N**2. Flip both together (ADR 0007)."
        )


def test_account_scoped_trade_without_multi_account_is_legal():
    """The state a broker occupies between migration steps 1 and 3.

    Step 1 gives the trade fn its account_id kwarg (account_scoped_trade=True);
    step 3 flips multi_account. In between, the engine does not fan out per
    account, so the pairing is safe. This test fails if anyone makes the
    invariant bidirectional.
    """
    midway = registry.BrokerSpec(
        name="Midway",
        session_key="midway",
        credentials=(),
        rate_limit=1,
        trade="brokers.fennel:fennelTrade",
        holdings="brokers.fennel:fennelGetHoldings",
        session_getter="brokers.fennel:get_fennel_session",
        multi_account=False,
        account_scoped_trade=True,
    )
    assert not _violates_account_flag_invariant(midway)


def test_malformed_ref_raises():
    with pytest.raises(ValueError):
        registry._resolve("not_a_valid_ref")


def test_unknown_broker_raises():
    with pytest.raises(KeyError):
        registry.resolve_trade("Nonexistent")
    assert registry.get("Nonexistent") is None


def test_session_getter_binding_convention():
    """Each spec's session_getter points at this broker's own
    `brokers.<session_key>:get_<session_key>_session` — guards against a
    wrong-broker binding (e.g. Tradier pointing at get_schwab_session). Pure
    data check; resolves nothing."""
    for spec in registry.all_specs():
        assert spec.session_getter == (
            f"brokers.{spec.session_key}:get_{spec.session_key}_session"
        ), spec.name


def test_broker_functions_map_shape():
    """broker_functions_map() reproduces the {name: {trade, holdings, validate?}}
    shape the CLI/TUI consume — validate present only for brokers that have one."""
    fmap = registry.broker_functions_map()
    assert set(fmap.keys()) == set(registry.enabled_names())
    for name, fns in fmap.items():
        assert fns["trade"] is registry.resolve_trade(name), name
        assert fns["holdings"] is registry.resolve_holdings(name), name
        spec = registry.get(name)
        assert spec is not None
        if spec.validate is None:
            assert "validate" not in fns, name
        else:
            assert fns["validate"] is registry.resolve_validate(name), name


def test_get_broker_function_respects_enabled_and_type():
    for name in registry.enabled_names():
        assert callable(registry.get_broker_function(name, "trade")), name
        assert callable(registry.get_broker_function(name, "holdings")), name
    assert registry.get_broker_function("Nonexistent", "trade") is None
    assert registry.get_broker_function("Robinhood", "bogus_type") is None


# --- 3. Isolation (the ADR-0003 promise, enforced) -------------------------


def test_importing_registry_imports_no_broker_sdk():
    """`import brokers.registry` must not pull in any broker SDK.

    Run in a clean subprocess so prior imports in this session don't mask it.
    """
    sdk_modules = [
        "robin_stocks",
        "tastytrade",
        "firstrade",
        "schwab",
        "bbae_invest_api",
        "webull",
        "zendriver",
    ]
    code = (
        "import sys; import brokers.registry; "
        f"loaded=[m for m in {sdk_modules!r} if m in sys.modules]; "
        "print(','.join(loaded))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(SRC),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    loaded = [m for m in result.stdout.strip().split(",") if m]
    assert loaded == [], f"registry import pulled in broker SDKs: {loaded}"


def test_a_resolved_broker_call_gets_its_session_and_one_rate_limit_slot(monkeypatch):
    """Whichever surface calls a broker operation (engine, CLI holdings, TUI,
    pre-flight validate), the broker's limit is paid exactly once and the
    function receives the broker's session."""
    import asyncio

    from brokers import base
    from brokers.session_manager import session_manager

    slots: list[tuple[str, float]] = []
    seen: list[tuple] = []

    async def record(name, calls_per_second=None):
        slots.append((name, calls_per_second))

    async def op(session, *args):
        seen.append((session, *args))
        return True

    async def a_session(name):
        return {"token": "t"}

    spec = registry.BrokerSpec(
        name="Slow", session_key="slow", credentials=(), rate_limit=0.5,
        trade="t:op", holdings="h:op", session_getter="s:op",
    )
    monkeypatch.setitem(registry.BROKERS, "Slow", spec)
    monkeypatch.setattr(registry, "_resolve", lambda ref: op)
    monkeypatch.setattr(registry, "_call_cache", {})
    monkeypatch.setattr(base.rate_limiter, "wait_if_needed", record)
    monkeypatch.setattr(session_manager, "get_session", a_session)

    assert asyncio.run(registry.resolve_trade("Slow")("buy", 1, "X", None)) is True
    asyncio.run(registry.resolve_holdings("Slow")("X"))
    assert slots == [("Slow", 0.5), ("Slow", 0.5)]
    assert seen == [({"token": "t"}, "buy", 1, "X", None), ({"token": "t"}, "X")]


def test_a_broker_without_a_session_is_skipped_without_calling_it(monkeypatch):
    import asyncio

    from brokers.session_manager import session_manager

    calls: list[int] = []

    async def op(session, *args):
        calls.append(1)

    async def no_session(name):
        return None

    spec = registry.BrokerSpec(
        name="Off", session_key="off", credentials=(), rate_limit=1,
        trade="t:op", holdings="h:op", session_getter="s:op", validate="v:op",
    )
    monkeypatch.setitem(registry.BROKERS, "Off", spec)
    monkeypatch.setattr(registry, "_resolve", lambda ref: op)
    monkeypatch.setattr(registry, "_call_cache", {})
    monkeypatch.setattr(session_manager, "get_session", no_session)

    assert asyncio.run(registry.resolve_trade("Off")("buy", 1, "X", None)) is None
    assert asyncio.run(registry.resolve_validate("Off")("buy", 1, "X", None)) == (None, "")
    assert calls == []
