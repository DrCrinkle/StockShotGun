"""robinTrade places exactly one order, for the account it is given."""

from __future__ import annotations

import asyncio
import inspect

import pytest

from brokers import robinhood


@pytest.fixture
def orders(monkeypatch):
    placed: list[str] = []

    async def accounts():
        return [
            {"account_number": "R1", "brokerage_account_type": "individual"},
            {"account_number": "R2", "brokerage_account_type": "ira"},
        ]

    def order_buy_market(**args):
        placed.append(args["account_number"])
        return {"id": "o1", "state": "queued"}

    monkeypatch.setattr(robinhood, "_get_robinhood_accounts", accounts)
    monkeypatch.setattr(robinhood.rh, "order_buy_market", order_buy_market)
    return placed


def test_one_order_for_the_named_account_only(orders):
    assert asyncio.run(robinhood.robinTrade({}, "buy", 1, "AREB", None, "R2")) is True
    assert orders == ["R2"]


def test_an_account_not_on_the_login_is_never_traded(orders):
    assert asyncio.run(robinhood.robinTrade({}, "buy", 1, "AREB", None, "R9")) is False
    assert orders == []


def test_validate_raises_a_failed_check_for_the_engine_to_report(monkeypatch):
    """The engine's pre-flight turns a raising validate into one skipped
    broker with a one-line reason; brokers do not truncate it themselves."""

    def quote_down(ticker):
        raise ConnectionError("quotes unavailable\nretry later")

    monkeypatch.setattr(robinhood.rh, "get_latest_price", quote_down)
    with pytest.raises(ConnectionError, match="retry later"):
        asyncio.run(robinhood.robinValidate({}, "buy", 1, "AREB", None))


def test_there_is_no_blind_fan_out():
    """Without an account the call is a TypeError, not an order on every
    account (one leg per account against a fan-out places N*N orders)."""
    parameter = inspect.signature(robinhood.robinTrade).parameters["account_id"]
    assert parameter.default is inspect.Parameter.empty
