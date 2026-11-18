"""Tests for the single-source-of-truth broker registry (ADR 0004).

These three properties are impossible to assert against the old five-registry
layout — they are the whole point of the registry:

1. consistency  — every spec resolves to real callables; flags are coherent
2. isolation    — importing the registry imports no broker SDK
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from brokers import registry

SRC = Path(__file__).resolve().parents[1] / "src"

# Broker refs below point at these module-level ops so the real lazy
# resolution path runs; each op records what the call wrapper handed it.
_seen: list[tuple] = []


async def _recording_op(session, *args):
    _seen.append((session, *args))
    return True


async def _never_called_op(session, *args):
    _seen.append(("called", session, *args))


async def _never_called_validate(session, *args):
    _seen.append(("validated", session, *args))


def _ref(fn) -> str:
    return f"{__name__}:{fn.__name__}"


# --- 1. Consistency --------------------------------------------------------


def test_every_spec_resolves_to_callables():
    """Every lazy ref resolves to a callable. Catches symbol typos in CI."""
    for spec in registry.all_specs():
        assert callable(registry.resolve_trade(spec.name)), spec.name
        assert callable(registry.resolve_holdings(spec.name)), spec.name
        assert callable(registry.resolve_session_getter(spec.name)), spec.name
        if spec.setup:
            assert callable(registry.resolve_setup(spec.name)), spec.name


def test_validate_presence_matches_spec():
    """resolve_validate returns None exactly when the spec declares no validate."""
    for spec in registry.all_specs():
        resolved = registry.resolve_validate(spec.name)
        if spec.validate is None:
            assert resolved is None, spec.name
        else:
            assert callable(resolved), spec.name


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
        credentials=(),
        rate_limit=1,
        trade="brokers.fennel:fennelTrade",
        holdings="brokers.fennel:fennelGetHoldings",
        session_getter="brokers.fennel:get_fennel_session",
        multi_account=False,
        account_scoped_trade=True,
    )
    assert not _violates_account_flag_invariant(midway)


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


# --- 2. Isolation (the ADR-0003 promise, enforced) -------------------------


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

    async def record(name, calls_per_second=None):
        slots.append((name, calls_per_second))

    async def a_session(name):
        return {"token": "t"}

    ref = _ref(_recording_op)
    spec = registry.BrokerSpec(
        name="Slow", credentials=(), rate_limit=0.5,
        trade=ref, holdings=ref, session_getter=ref,
    )
    monkeypatch.setitem(registry.BROKERS, "Slow", spec)
    monkeypatch.setattr(base.rate_limiter, "wait_if_needed", record)
    monkeypatch.setattr(session_manager, "get_session", a_session)
    _seen.clear()

    assert asyncio.run(registry.resolve_trade("Slow")("buy", 1, "X", None)) is True
    asyncio.run(registry.resolve_holdings("Slow")("X"))
    assert slots == [("Slow", 0.5), ("Slow", 0.5)]
    assert _seen == [({"token": "t"}, "buy", 1, "X", None), ({"token": "t"}, "X")]


def test_a_broker_without_a_session_is_skipped_without_calling_it(monkeypatch):
    import asyncio

    from brokers.session_manager import session_manager

    async def no_session(name):
        return None

    ref = _ref(_never_called_op)
    spec = registry.BrokerSpec(
        name="Off", credentials=(), rate_limit=1,
        trade=ref, holdings=ref, session_getter=ref,
        validate=_ref(_never_called_validate),
    )
    monkeypatch.setitem(registry.BROKERS, "Off", spec)
    monkeypatch.setattr(session_manager, "get_session", no_session)
    _seen.clear()

    assert asyncio.run(registry.resolve_trade("Off")("buy", 1, "X", None)) is None
    assert asyncio.run(registry.resolve_validate("Off")("buy", 1, "X", None)) == (None, "")
    assert _seen == []


def test_webull_spends_one_rate_limit_slot_per_request_not_two(monkeypatch):
    """webull._request paces every signed request (one call can send an order
    per account), so the registry wrapper must not spend a second slot."""
    import asyncio

    from brokers import base, webull
    from brokers.session_manager import session_manager

    slots: list[str] = []

    async def record(name, calls_per_second=None):
        slots.append(name)

    async def a_session(name):
        profile = {"name": "main", "app_key": "k", "app_secret": "s", "region": "us"}
        return {"profiles": [{"name": "main", "token": "t", "account_ids": ["W1"], "profile": profile}]}

    class _Ok:
        status_code = 200

        def json(self):
            return []

    async def get(url, params=None, headers=None):
        return _Ok()

    monkeypatch.setattr(base.rate_limiter, "wait_if_needed", record)
    monkeypatch.setattr(session_manager, "get_session", a_session)
    monkeypatch.setattr(webull.http_client, "get", get)

    assert asyncio.run(registry.resolve_holdings("Webull")("AREB")) == {"W1": []}
    assert slots == ["Webull"]
