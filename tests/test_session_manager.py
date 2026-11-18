"""The session lifecycle every broker shares: no credentials (skip), login
failed (error, retried after a while), ok (cached)."""

from __future__ import annotations

import asyncio
import importlib

import pytest

import interaction
from brokers import registry
from brokers.errors import BrokerLoginFailed
from brokers.session_manager import BrokerSessionManager
from rsa_domain.ratio import parse_ratio
from rsa_domain.service import sweep_ticker
from rsa_domain.sweep import HoldingsOutcome, SweepStatus

# `brokers` exports the manager instance under the module name.
session_module = importlib.import_module("brokers.session_manager")


@pytest.fixture
def fake_broker(monkeypatch):
    calls: list[int] = []
    behaviour = {"result": {"account_ids": ["a1"]}}

    async def getter():
        calls.append(1)
        await asyncio.sleep(0)
        if isinstance(behaviour["result"], BaseException):
            raise behaviour["result"]
        return behaviour["result"]

    spec = registry.BrokerSpec(
        name="Fake",
        session_key="fake",
        credentials=(registry.Credential("FAKE_TOKEN", "Token"),),
        trade="x:y",
        holdings="brokers.holdings:total_quantity",  # never reached: no session
        session_getter="x:y",
        rate_limit=1,
    )
    monkeypatch.setitem(registry.BROKERS, "Fake", spec)
    monkeypatch.setattr(registry, "resolve_session_getter", lambda name: getter)
    monkeypatch.setenv("FAKE_TOKEN", "t")
    return calls, behaviour


def test_concurrent_callers_initialize_once(fake_broker):
    calls, _ = fake_broker
    manager = BrokerSessionManager()

    async def both():
        return await asyncio.gather(manager.get_session("Fake"), manager.get_session("Fake"))

    first, second = asyncio.run(both())
    assert first == second == {"account_ids": ["a1"]}
    assert len(calls) == 1


def test_missing_credentials_never_call_the_getter(fake_broker, monkeypatch):
    calls, _ = fake_broker
    monkeypatch.delenv("FAKE_TOKEN")
    assert asyncio.run(BrokerSessionManager().get_session("Fake")) is None
    assert calls == []


def test_a_failed_login_raises_and_is_not_retried_while_fresh(fake_broker):
    calls, behaviour = fake_broker
    behaviour["result"] = RuntimeError("bad password")
    now = [1000.0]
    manager = BrokerSessionManager(clock=lambda: now[0])
    for _ in range(2):
        with pytest.raises(BrokerLoginFailed, match="bad password"):
            asyncio.run(manager.get_session("Fake"))
    assert len(calls) == 1
    assert manager.peek("Fake") is None


def test_a_failed_login_is_tried_again_once_the_window_passes(fake_broker):
    calls, behaviour = fake_broker
    behaviour["result"] = RuntimeError("bad password")
    now = [1000.0]
    manager = BrokerSessionManager(clock=lambda: now[0])
    with pytest.raises(BrokerLoginFailed):
        asyncio.run(manager.get_session("Fake"))
    behaviour["result"] = {"account_ids": ["a1"]}
    now[0] += session_module.LOGIN_RETRY_AFTER_S
    assert asyncio.run(manager.get_session("Fake")) == {"account_ids": ["a1"]}
    assert len(calls) == 2


def test_legs_queued_behind_a_failed_login_do_not_log_in_again(fake_broker):
    calls, behaviour = fake_broker
    behaviour["result"] = RuntimeError("bad password")
    manager = BrokerSessionManager()

    async def three():
        return await asyncio.gather(
            *(manager.get_session("Fake") for _ in range(3)), return_exceptions=True
        )

    results = asyncio.run(three())
    assert all(isinstance(r, BrokerLoginFailed) for r in results)
    assert len(calls) == 1


def test_initializing_many_brokers_survives_one_failed_login(fake_broker, capsys):
    _, behaviour = fake_broker
    behaviour["result"] = RuntimeError("bad password")
    manager = BrokerSessionManager()
    asyncio.run(manager.initialize_selected_sessions(["Fake"]))
    assert "Fake login failed: bad password" in capsys.readouterr().out


def test_peek_never_logs_in(fake_broker):
    calls, _ = fake_broker
    manager = BrokerSessionManager()
    assert manager.peek("Fake") is None
    assert calls == []
    asyncio.run(manager.get_session("Fake"))
    assert manager.peek("Fake") == {"account_ids": ["a1"]}


def test_a_failed_login_reaches_the_caller_of_a_broker_operation(fake_broker, monkeypatch):
    """The registry wrapper raises instead of returning the skip value, so a
    trade leg records a failure and a sweep reads ERROR, never SKIPPED."""
    _, behaviour = fake_broker
    behaviour["result"] = RuntimeError("bad password")
    monkeypatch.setattr(session_module, "session_manager", BrokerSessionManager())
    with pytest.raises(BrokerLoginFailed):
        asyncio.run(registry.resolve_holdings("Fake")("AREB"))

    async def read(broker, symbol):
        return await registry.resolve_holdings(broker)(symbol)

    [result] = asyncio.run(sweep_ticker("AREB", parse_ratio("1:25"), 3, ["Fake"], read))
    assert result.status == SweepStatus.ERROR
    assert result.holdings_outcome == HoldingsOutcome.AUTH_FAILURE


def test_a_login_needing_a_human_propagates_and_is_not_cached(fake_broker):
    calls, behaviour = fake_broker
    behaviour["result"] = interaction.InteractionRequired("PIN: ")
    manager = BrokerSessionManager()
    with pytest.raises(interaction.InteractionRequired):
        asyncio.run(manager.get_session("Fake"))
    behaviour["result"] = {"account_ids": ["a1"]}
    assert asyncio.run(manager.get_session("Fake")) == {"account_ids": ["a1"]}
    assert len(calls) == 2
