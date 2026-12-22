"""Public SELL guard and fee read-back.

A Public SELL outside the regular session is never sent; a placed SELL has
its fee read from account history and reported, loudly when it is above the
routine one-cent regulatory fee, and as UNKNOWN (never "no fee") when it
cannot be read. Buys are untouched. No network: `http_client` is replaced by
a scripted fake, and the clock by a fixed UTC instant.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

import market_hours
from brokers import public, registry

IN_SESSION = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)  # 10:00 ET Thursday
AFTER_HOURS = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)  # 17:00 ET
SATURDAY = datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)


class _Response:
    def __init__(self, status_code: int = 200, body: Any = None) -> None:
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = ""

    def json(self) -> Any:
        return self._body


class _FakeClient:
    """Answers order posts with 200, and each GET from a per-kind script
    (the last entry repeats)."""

    def __init__(self, orders=None, history=None) -> None:
        self.posts: list[dict[str, Any]] = []
        self.gets: list[str] = []
        self._orders = list(orders or [])
        self._history = list(history or [])

    async def post(self, url, headers=None, json: dict[str, Any] | None = None, **_):
        assert json is not None
        self.posts.append({"url": url, "json": json})
        return _Response(200, {"orderId": json["orderId"]})

    async def get(self, url, headers=None, params=None, **_):
        self.gets.append(url)
        script = self._history if url.endswith("/history") else self._orders
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, Exception):
            raise item
        return item


def _order(status="FILLED", filled: str | None = "3", created="2026-12-17T15:00:00.100Z"):
    return _Response(200, {"status": status, "filledQuantity": filled, "createdAt": created})


def _sell_row(qty="3", fees="0.01", principal="4.50", net="4.49", ticker="KAPA",
              stamp="2026-12-17T15:00:01.200Z"):
    return {
        "timestamp": stamp, "type": "TRADE", "subType": "TRADE", "symbol": ticker,
        "securityType": "EQUITY", "side": "SELL", "description": f"SELL {qty} {ticker} at 1.50",
        "netAmount": net, "principalAmount": principal, "quantity": f"-{qty}",
        "direction": None, "fees": fees,
    }


def _history(*rows):
    return _Response(200, {"transactions": list(rows)})


@pytest.fixture
def public_session(broker_sessions, monkeypatch):
    broker_sessions["Public"] = {"access_token": "fake-token", "account_ids": ["acct-1"]}

    async def token(session):
        return "fake-token"

    monkeypatch.setattr(public, "_refresh_token_if_needed", token)
    monkeypatch.setattr(public, "FEE_POLL_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(public, "FEE_ORDER_WAIT_SECONDS", 0)
    monkeypatch.setattr(public, "FEE_HISTORY_WAIT_SECONDS", 0)


def _at(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(market_hours, "utc_now", lambda: moment)


@pytest.mark.parametrize('name', [n for n in registry.enabled_names() if n != 'Public'])
def test_public_session_rule_does_not_change_other_broker_dispatch(name, monkeypatch, broker_sessions):
    sent = []
    async def send(session, side, qty, ticker, price, **kwargs):
        sent.append((side, qty, ticker, price, kwargs))
        return True

    spec = registry.get(name)
    assert spec is not None
    broker_sessions[name] = {'fixture': True}
    monkeypatch.setattr(registry, '_call_cache', {})
    monkeypatch.setattr(registry, '_resolve', lambda ref: send)
    trade = registry.resolve_trade(name)
    target = {'account_id': 'A'} if spec.account_scoped else {}
    for moment in (IN_SESSION, AFTER_HOURS):
        _at(monkeypatch, moment)
        assert asyncio.run(trade('sell', 1, 'XYZ', 1, **target))
    assert sent == [('sell', 1, 'XYZ', 1, target)] * 2


def _client(monkeypatch, **script) -> _FakeClient:
    client = _FakeClient(**script)
    monkeypatch.setattr(public, "http_client", client)
    return client


def _trade(side, qty=3, ticker="KAPA"):
    return asyncio.run(registry.resolve_trade("Public")(side, qty, ticker, None))


# --- market-hours guard ----------------------------------------------------


@pytest.mark.parametrize("moment", [AFTER_HOURS, SATURDAY])
def test_sell_outside_the_session_is_not_sent(public_session, monkeypatch, capsys, moment):
    _at(monkeypatch, moment)
    client = _client(monkeypatch)

    assert _trade("sell") is False
    assert client.posts == []
    assert "Public SELL held: outside regular US market hours" in capsys.readouterr().out


def test_buy_outside_the_session_is_still_sent(public_session, monkeypatch):
    _at(monkeypatch, AFTER_HOURS)
    client = _client(monkeypatch)

    assert _trade("buy") is True
    assert [p["json"]["orderSide"] for p in client.posts] == ["BUY"]
    assert client.gets == []  # no fee read on a buy


def test_preflight_refuses_an_out_of_session_sell_and_passes_a_buy(public_session, monkeypatch):
    _at(monkeypatch, AFTER_HOURS)
    validate = registry.resolve_validate("Public")
    assert validate is not None

    ok, reason = asyncio.run(validate("sell", 3, "KAPA", None))
    assert ok is False and "outside regular US market hours" in reason
    assert asyncio.run(validate("buy", 3, "KAPA", None)) == (True, "")

    _at(monkeypatch, IN_SESSION)
    assert asyncio.run(validate("sell", 3, "KAPA", None)) == (True, "")


# --- fee read-back ---------------------------------------------------------


def test_routine_fee_is_reported_without_alarm(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    _client(monkeypatch, orders=[_order()], history=[_history(_sell_row())])

    assert _trade("sell") is True
    out = capsys.readouterr().out
    assert "Public fee for SELL KAPA on Public account acct-1" in out
    assert "$0.01" in out
    assert "PUBLIC FEE CHARGED" not in out and "UNKNOWN" not in out


def test_reverse_split_fee_in_the_fees_field_is_loud(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    row = _sell_row(fees="1.00", net="3.50")
    _client(monkeypatch, orders=[_order()], history=[_history(row)])

    assert _trade("sell") is True
    out = capsys.readouterr().out
    assert "⚠⚠ PUBLIC FEE CHARGED: $1.00 on SELL KAPA" in out


def test_fee_withheld_from_proceeds_but_not_named_is_loud(public_session, monkeypatch, capsys):
    """Where the $0.99 posts is unobserved: a net short of principal less fees
    counts as a charge too."""
    _at(monkeypatch, IN_SESSION)
    row = _sell_row(fees="0.01", net="3.50")
    _client(monkeypatch, orders=[_order()], history=[_history(row)])

    _trade("sell")
    out = capsys.readouterr().out
    assert "PUBLIC FEE CHARGED: $1.00" in out
    assert "$0.99 more withheld from the proceeds" in out


def test_separately_posted_fee_row_is_loud(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    fee_row = {
        "timestamp": "2026-12-17T15:00:02Z", "type": "MONEY_MOVEMENT", "subType": "MISC",
        "symbol": "KAPA", "side": None, "description": "Reverse split sell fee",
        "netAmount": "-0.99", "principalAmount": None, "quantity": None,
        "direction": "OUTGOING", "fees": None,
    }
    _client(monkeypatch, orders=[_order()], history=[_history(_sell_row(), fee_row)])

    _trade("sell")
    assert "PUBLIC FEE CHARGED: $1.00" in capsys.readouterr().out


def test_symbol_less_debit_in_the_window_makes_the_fee_uncertain(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    debit = {
        "timestamp": "2026-12-17T15:00:02Z", "type": "MONEY_MOVEMENT", "subType": "MISC",
        "symbol": None, "side": None, "description": "Cash adjusted",
        "netAmount": "-0.99", "principalAmount": None, "quantity": None,
        "direction": "OUTGOING", "fees": None,
    }
    _client(monkeypatch, orders=[_order()], history=[_history(_sell_row(), debit)])

    _trade("sell")
    out = capsys.readouterr().out
    assert "⚠ Public fee UNCERTAIN for SELL KAPA" in out
    assert "unattributed debit 'Cash adjusted' -0.99" in out


def test_dividend_reinvest_buy_of_the_ticker_is_not_a_charge(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    drip = {
        "timestamp": "2026-12-17T15:00:02Z", "type": "TRADE", "subType": "MISC",
        "symbol": "KAPA", "side": "BUY", "description": "Dividend reinvested",
        "netAmount": "-0.31", "principalAmount": "-0.31", "quantity": "0.00147",
        "direction": None, "fees": "0.00",
    }
    _client(monkeypatch, orders=[_order()], history=[_history(_sell_row(), drip)])

    _trade("sell")
    out = capsys.readouterr().out
    assert "Public fee for SELL KAPA" in out and "⚠" not in out


def test_unfilled_order_is_unknown_not_no_fee(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    _client(monkeypatch, orders=[_order(status="NEW", filled=None)])

    assert _trade("sell") is True
    out = capsys.readouterr().out
    assert "⚠ Public fee UNKNOWN for SELL KAPA" in out
    assert "not filled" in out and "This is not 'no fee'" in out


def test_fill_not_yet_in_history_is_unknown(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    _client(monkeypatch, orders=[_order()], history=[_history()])

    _trade("sell")
    out = capsys.readouterr().out
    assert "UNKNOWN" in out and "fill not posted to account history" in out


def test_history_error_is_unknown_and_the_sell_still_counts_as_placed(
    public_session, monkeypatch, capsys
):
    _at(monkeypatch, IN_SESSION)
    _client(monkeypatch, orders=[_order()], history=[_Response(500, {"message": "boom"})])

    assert _trade("sell") is True
    assert "UNKNOWN" in capsys.readouterr().out


def test_network_failure_reading_the_fee_does_not_fail_the_sell(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    _client(monkeypatch, orders=[RuntimeError("connection reset")])

    assert _trade("sell") is True
    assert "UNKNOWN" in capsys.readouterr().out


def test_more_sell_rows_than_the_fill_is_unattributable(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    rows = _history(_sell_row(), _sell_row(stamp="2026-12-17T15:00:03Z"))
    _client(monkeypatch, orders=[_order()], history=[rows])

    _trade("sell")
    out = capsys.readouterr().out
    assert "UNKNOWN" in out and "cannot tell which are this order's" in out


def test_order_404_right_after_placing_is_polled_again(public_session, monkeypatch, capsys):
    _at(monkeypatch, IN_SESSION)
    monkeypatch.setattr(public, "FEE_ORDER_WAIT_SECONDS", 60)
    _client(
        monkeypatch,
        orders=[_Response(404), _order(status="NEW", filled=None), _order()],
        history=[_history(_sell_row())],
    )

    _trade("sell")
    assert "Public fee for SELL KAPA" in capsys.readouterr().out
