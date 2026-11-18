"""Fennel account-scoped dispatch through the registry call wrapper.

No live credentials or network: the session comes from the `broker_sessions`
fixture and `http_client.post` is replaced by a recorder.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from brokers import fennel
from brokers import registry


@pytest.fixture
def fennel_accounts(broker_sessions):
    def seed(account_ids: list[str]) -> None:
        broker_sessions["Fennel"] = {"access_token": "fake-token", "account_ids": account_ids}

    return seed


class _FakePostResponse:
    def __init__(self, status_code: int = 200, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


def test_account_scoped_trade_hits_sdk_once_for_the_given_account(monkeypatch, fennel_accounts):
    """The P1 fix's core guarantee: calling `fennelTrade(..., account_id=...)`
    places exactly ONE order, for exactly that account — the old internal
    loop over every session account_id must NOT run on this path."""
    fennel_accounts(["acct-A", "acct-B", "acct-C"])

    calls: list[dict[str, Any]] = []

    async def fake_post(url: str, headers=None, json=None, timeout=None):
        calls.append({"url": url, "json": json})
        return _FakePostResponse(status_code=200)

    monkeypatch.setattr(fennel.http_client, "post", fake_post)

    result = asyncio.run(
        registry.resolve_trade("Fennel")("buy", 10, "TSLA", 5.0, account_id="acct-B")
    )

    assert result is True
    assert len(calls) == 1  # exactly one SDK call — no internal fan-out
    assert calls[0]["json"]["account_id"] == "acct-B"
    assert calls[0]["json"]["symbol"] == "TSLA"
    assert calls[0]["json"]["shares"] == 10


def test_account_scoped_trade_failure_reports_false_without_touching_other_accounts(
    monkeypatch, fennel_accounts
):
    """A failed order for the targeted account must report False and still
    never touch the other session accounts (no silent fallback fan-out)."""
    fennel_accounts(["acct-A", "acct-B"])

    calls: list[dict[str, Any]] = []

    async def fake_post(url: str, headers=None, json=None, timeout=None):
        calls.append({"json": json})
        return _FakePostResponse(status_code=400, text="rejected")

    monkeypatch.setattr(fennel.http_client, "post", fake_post)

    result = asyncio.run(
        registry.resolve_trade("Fennel")("buy", 10, "TSLA", 5.0, account_id="acct-A")
    )

    assert result is False
    assert len(calls) == 1
    assert calls[0]["json"]["account_id"] == "acct-A"
