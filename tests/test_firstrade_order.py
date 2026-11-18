"""Firstrade's Trade and Validate send the same order (one builder)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from brokers import firstrade


@pytest.fixture
def sdk(monkeypatch):
    """A Firstrade SDK quoting `last` that records every place_order call."""
    placed: list[dict[str, Any]] = []
    quote = {"last": 0.5}

    class _Order:
        def __init__(self, session):
            pass

        def place_order(self, **params):
            placed.append(params)
            return {"message": "Normal", "result": {"order_id": "1"}}

    monkeypatch.setattr(
        firstrade.ft_account,
        "FTAccountData",
        lambda session: SimpleNamespace(account_numbers=["F1"]),
    )
    monkeypatch.setattr(
        firstrade.symbols,
        "SymbolQuote",
        lambda session, account, ticker: SimpleNamespace(last=quote["last"]),
    )
    monkeypatch.setattr(firstrade.order, "Order", _Order)
    return placed, quote


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("last", [0.5, 5.0])
def test_validate_previews_the_order_trade_places(sdk, side, last):
    placed, quote = sdk
    quote["last"] = last
    asyncio.run(firstrade.firstradeTrade(object(), side, 1, "AREB", None))
    traded = placed[0]
    placed.clear()
    asyncio.run(firstrade.firstradeValidate(object(), side, 1, "AREB", None))
    previewed = placed[0]
    assert previewed.pop("dry_run") is True
    assert traded.pop("dry_run") is False
    assert previewed == traded


def test_a_sub_dollar_sell_is_a_limit_one_cent_under_the_last_price(sdk):
    """Firstrade refuses market orders under $1; Validate used to preview
    the sell as a market order and so never saw what Trade would send."""
    placed, _ = sdk
    asyncio.run(firstrade.firstradeValidate(object(), "sell", 1, "AREB", None))
    assert placed[0]["price_type"] == firstrade.order.PriceType.LIMIT
    assert placed[0]["price"] == pytest.approx(0.49)
