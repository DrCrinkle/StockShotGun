"""The session lifecycle every broker shares: init once, None without credentials."""

from __future__ import annotations

import asyncio

import pytest

import interaction
from brokers import registry
from brokers.session_manager import BrokerSessionManager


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
        holdings="x:y",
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


def test_a_failed_login_is_none_and_not_retried(fake_broker):
    calls, behaviour = fake_broker
    behaviour["result"] = RuntimeError("bad password")
    manager = BrokerSessionManager()
    assert asyncio.run(manager.get_session("Fake")) is None
    assert asyncio.run(manager.get_session("Fake")) is None
    assert len(calls) == 1


def test_a_login_needing_a_human_propagates_and_is_not_cached(fake_broker):
    calls, behaviour = fake_broker
    behaviour["result"] = interaction.InteractionRequired("PIN: ")
    manager = BrokerSessionManager()
    with pytest.raises(interaction.InteractionRequired):
        asyncio.run(manager.get_session("Fake"))
    behaviour["result"] = {"account_ids": ["a1"]}
    assert asyncio.run(manager.get_session("Fake")) == {"account_ids": ["a1"]}
    assert len(calls) == 2
