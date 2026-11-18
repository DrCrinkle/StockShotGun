"""TastyTrade order construction: the quantity sent is the quantity asked for."""

import asyncio
from decimal import Decimal

from brokers import tastytrade


class _FakeEquity:
    def build_leg(self, quantity, action):
        return {"quantity": quantity, "action": action}


def _built_quantity(monkeypatch, qty):
    async def fake_get(session, ticker):
        return _FakeEquity()

    captured = {}

    def fake_new_order(**kwargs):
        captured.update(kwargs)
        return kwargs

    monkeypatch.setattr(tastytrade.Equity, "get", fake_get)
    monkeypatch.setattr(tastytrade, "NewOrder", fake_new_order)
    asyncio.run(tastytrade._build_order(None, "sell", qty, "OPHI", None))
    return captured["legs"][0]["quantity"]


def test_fractional_float_quantity_keeps_its_decimal_digits(monkeypatch):
    # Decimal(0.6) is 0.59999999999999997779..., which TastyTrade rejects
    # with fractional_equity_invalid_fractional_precision.
    assert _built_quantity(monkeypatch, 0.6) == Decimal("0.6")
    assert _built_quantity(monkeypatch, 0.14285) == Decimal("0.14285")


def test_whole_share_quantity_is_unchanged(monkeypatch):
    assert _built_quantity(monkeypatch, 1) == Decimal("1")
    assert _built_quantity(monkeypatch, 1.0) == Decimal("1")
