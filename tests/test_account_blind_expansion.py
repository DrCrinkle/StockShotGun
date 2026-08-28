"""Account-blind leg expansion.

Brokers whose trade fn takes no account_id place ONE leg that the broker fans
out across all its accounts. The ledger recorded that as a single "primary"
position, so run_sweep (which iterates ledger positions) never swept the other
accounts. Worse, _coerce_qty returns the FIRST matching account's quantity, so
3 accounts holding 1 share each reported observed=1 against pre_split_qty=1 —
a healthy-looking match hiding two untracked accounts (2026-08-28).
"""

import asyncio

import pytest

from execution.engine import ExecutionEngine, _accounts_holding, _coerce_qty


class _Stub:
    """Minimal carrier for the expansion method (it only reads broker_servers)."""

    _expand_blind_account_legs = ExecutionEngine._expand_blind_account_legs

    def __init__(self, servers):
        self.broker_servers = servers


class FakeServer:
    def __init__(self, holdings=None, raises=None):
        self._holdings = holdings
        self._raises = raises
        self.calls = 0

    async def get_holdings_at_broker(self, ticker=None):
        self.calls += 1
        if self._raises:
            raise self._raises
        return self._holdings


def _expand(servers, legs, ticker="KAPA"):
    return asyncio.run(_Stub(servers)._expand_blind_account_legs(ticker, legs))


# ---------------------------------------------------------------- extraction
def test_account_keyed_holdings_yield_every_account():
    holdings = {"acc1": {"KAPA": 1}, "acc2": {"KAPA": 1}, "acc3": {"KAPA": 1}}
    assert _accounts_holding(holdings, "KAPA") == {"acc1": 1.0, "acc2": 1.0, "acc3": 1.0}


def test_coerce_qty_only_sees_the_first_account():
    # The exact behaviour that made the under-count invisible.
    holdings = {"acc1": {"KAPA": 1}, "acc2": {"KAPA": 1}, "acc3": {"KAPA": 1}}
    assert _coerce_qty(holdings, "KAPA") == 1.0
    assert len(_accounts_holding(holdings, "KAPA")) == 3


def test_flat_holdings_report_under_primary():
    assert _accounts_holding({"KAPA": 4}, "KAPA") == {"primary": 4.0}


def test_per_account_position_lists_are_understood():
    holdings = {"5WV087": [{"symbol": "KAPA", "qty": 2}, {"symbol": "VTI", "qty": 9}]}
    assert _accounts_holding(holdings, "KAPA") == {"5WV087": 2.0}


def test_error_sentinel_is_not_treated_as_an_account():
    assert _accounts_holding({"_error": "boom"}, "KAPA") == {}


def test_absent_ticker_yields_nothing():
    assert _accounts_holding({"acc1": {"VTI": 3}}, "KAPA") == {}


# ---------------------------------------------------------------- expansion
def test_blind_leg_expands_to_one_leg_per_account():
    servers = {"TastyTrade": FakeServer({"a1": {"KAPA": 1}, "a2": {"KAPA": 1}, "a3": {"KAPA": 1}})}
    legs, notes = _expand(servers, [{"broker": "TastyTrade", "account_id": "primary", "ok": True}])
    assert len(legs) == 3
    assert sorted(l["account_id"] for l in legs) == ["a1", "a2", "a3"]
    assert all(l["ok"] for l in legs)
    assert any("expanded 1 leg into 3" in n for n in notes)


def test_leg_with_a_real_account_id_is_left_alone():
    # Fennel already reports per-account legs; never re-derive those.
    server = FakeServer({"x": {"KAPA": 1}, "y": {"KAPA": 1}})
    legs, notes = _expand({"Fennel": server}, [{"broker": "Fennel", "account_id": "acc-real", "ok": True}])
    assert legs == [{"broker": "Fennel", "account_id": "acc-real", "ok": True}]
    assert server.calls == 0
    assert notes == []


def test_holdings_error_keeps_the_original_position():
    servers = {"Public": FakeServer(raises=RuntimeError("401"))}
    legs, notes = _expand(servers, [{"broker": "Public", "account_id": "primary", "ok": True}])
    assert len(legs) == 1
    assert any("holdings read failed" in n for n in notes)


def test_single_account_broker_is_unchanged():
    servers = {"Public": FakeServer({"only": {"KAPA": 1}})}
    legs, _ = _expand(servers, [{"broker": "Public", "account_id": "primary", "ok": True}])
    assert len(legs) == 1
    assert legs[0]["account_id"] == "primary"


def test_invisible_holdings_keep_the_position_and_say_so():
    # Never drop a recorded position just because holdings were unreadable.
    servers = {"Public": FakeServer({})}
    legs, notes = _expand(servers, [{"broker": "Public", "account_id": "primary", "ok": True}])
    assert len(legs) == 1
    assert any("no per-account holdings visible" in n for n in notes)


def test_unregistered_broker_keeps_its_leg():
    legs, notes = _expand({}, [{"broker": "Ghost", "account_id": "primary", "ok": True}])
    assert len(legs) == 1
    assert notes == []


def test_mixed_brokers_expand_independently():
    servers = {
        "TastyTrade": FakeServer({"t1": {"KAPA": 1}, "t2": {"KAPA": 1}}),
        "Public": FakeServer({"p1": {"KAPA": 1}}),
    }
    legs, _ = _expand(servers, [
        {"broker": "TastyTrade", "account_id": "primary", "ok": True},
        {"broker": "Public", "account_id": "primary", "ok": True},
        {"broker": "Fennel", "account_id": "f1", "ok": True},
    ])
    per_broker = {}
    for l in legs:
        per_broker.setdefault(l["broker"], []).append(l["account_id"])
    assert sorted(per_broker["TastyTrade"]) == ["t1", "t2"]
    assert per_broker["Public"] == ["primary"]
    assert per_broker["Fennel"] == ["f1"]
