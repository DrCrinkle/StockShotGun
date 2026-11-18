"""Account-blind leg expansion.

Brokers whose trade fn takes no account_id place ONE leg that the broker fans
out across all its accounts. The ledger recorded that as a single "primary"
position, so run_sweep (which iterates ledger positions) never swept the other
accounts. Expansion rewrites such a leg into one per account holding the ticker.
"""

import asyncio

import pytest

from rsa_domain.service import expand_blind_legs
from rsa_domain.sweep import BrokerNotRegistered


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
    async def read(broker, symbol):
        # The engine's reader: a broker it does not run is an error.
        if broker not in servers:
            raise BrokerNotRegistered()
        return await servers[broker].get_holdings_at_broker(symbol)

    return asyncio.run(expand_blind_legs(ticker, legs, read))


# ---------------------------------------------------------------- expansion
def test_blind_leg_expands_to_one_leg_per_account():
    servers = {"TastyTrade": FakeServer({"a1": [{"symbol": "KAPA", "quantity": 1}], "a2": [{"symbol": "KAPA", "quantity": 1}], "a3": [{"symbol": "KAPA", "quantity": 1}]})}
    legs, notes = _expand(servers, [{"broker": "TastyTrade", "account_id": "primary", "ok": True}])
    assert len(legs) == 3
    assert sorted(l["account_id"] for l in legs) == ["a1", "a2", "a3"]
    assert all(l["ok"] for l in legs)
    assert any("expanded 1 leg into 3" in n for n in notes)


def test_leg_with_a_real_account_id_is_left_alone():
    # Fennel already reports per-account legs; never re-derive those.
    server = FakeServer({"x": [{"symbol": "KAPA", "quantity": 1}], "y": [{"symbol": "KAPA", "quantity": 1}]})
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
    servers = {"Public": FakeServer({"only": [{"symbol": "KAPA", "quantity": 1}]})}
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
        "TastyTrade": FakeServer({"t1": [{"symbol": "KAPA", "quantity": 1}], "t2": [{"symbol": "KAPA", "quantity": 1}]}),
        "Public": FakeServer({"p1": [{"symbol": "KAPA", "quantity": 1}]}),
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
