"""BBAE's Trade and Validate share one preparation of the order."""

from __future__ import annotations

import asyncio
from typing import Any

from brokers import bbae


class _FakeBBAE:
    def __init__(self, available: int = 0, validation: str = "Success") -> None:
        self.calls: list[tuple[str, Any]] = []
        self.available = available
        self.validation = validation

    def get_account_info(self):
        return {"Data": {"accountNumber": "B1"}}

    def check_stock_holdings(self, ticker, account):
        return {"Data": {"enableAmount": self.available}}

    def validate_buy(self, ticker, qty, side, account):
        self.calls.append(("validate_buy", (ticker, qty, account)))
        return {"Outcome": self.validation, "Message": "refused"}

    def validate_sell(self, ticker, qty, account):
        self.calls.append(("validate_sell", (ticker, qty, account)))
        return {"Outcome": self.validation, "Message": "refused"}

    def execute_buy(self, ticker, qty, account, dry_run=True, validation_response=None):
        self.calls.append(("execute_buy", dry_run))
        return validation_response

    def execute_sell(self, ticker, qty, account, price, dry_run=True):
        self.calls.append(("execute_sell", dry_run))
        return {"Outcome": "Success"}


def test_a_buy_is_validated_by_bbae_then_executed_with_that_validation():
    broker = _FakeBBAE()
    assert asyncio.run(bbae.bbaeTrade(broker, "buy", 1, "AREB", None)) is True
    assert broker.calls == [("validate_buy", ("AREB", 1, "B1")), ("execute_buy", False)]


def test_validate_reports_bbae_refusal_without_executing():
    broker = _FakeBBAE(validation="Failed")
    assert asyncio.run(bbae.bbaeValidate(broker, "buy", 1, "AREB", None)) == (False, "refused")
    assert [name for name, _ in broker.calls] == ["validate_buy"]


def test_a_sell_beyond_the_available_shares_is_never_sent():
    broker = _FakeBBAE(available=0)
    assert asyncio.run(bbae.bbaeTrade(broker, "sell", 1, "AREB", None)) is False
    ok, reason = asyncio.run(bbae.bbaeValidate(broker, "sell", 1, "AREB", None))
    assert ok is False and "Not enough shares" in reason
    assert broker.calls == []
