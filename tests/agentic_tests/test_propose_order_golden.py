"""ADR-0006 step-5 golden test for `ExecutionEngine.propose_order` — the one
propose path every caller (CLI, TUI, operator CLI, MCP server) now shares.

This is the INVERSE of the old `cli_bridge.apply_main_py_gate` characterization
test (deleted with `cli_bridge` itself, ADR 0006 step 5): that test pinned the
bridge's divergence from the ideal — one synthetic ``BrokerAccount(broker,
"primary")`` leg per broker, `dry_run` always `False` regardless of caller
intent. Now that every caller proposes through `ExecutionEngine.propose_order`,
this test pins the corrected behavior:

  1. `targets` on the built `OrderIntent` carries the REAL discovered accounts
     per broker (via `_discover_accounts` -> `list_accounts_at_broker`), not a
     single synthetic "primary" leg — including brokers that report more than
     one account (ADR 0001 multi-account fan-out).
  2. `dry_run` is bound from the caller's `propose_order(dry_run=...)` argument,
     not hardcoded.

The real gate runs; the assertions read the proposal `propose_order` returns.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from execution.in_process import ResolvedBroker, InProcessBroker
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from harness import fake_broker, make_core


def _fake_spec(name: str, account_ids: list[str]) -> ResolvedBroker:
    async def fake_trade(side, qty, ticker, price):
        return True

    async def fake_holdings(ticker=None):
        return {ticker or "ALL": 0.0}

    async def fake_list_accounts():
        return account_ids

    return fake_broker(
        name,
        trade_fn=fake_trade,
        holdings_fn=fake_holdings,
        list_accounts_fn=fake_list_accounts,
    )


@pytest.fixture
def engine(tmp_path: Path) -> ExecutionEngine:
    core = make_core(tmp_path)
    # "Public" reports a single account; "Robinhood" reports TWO — proving
    # propose_order discovers real per-broker accounts instead of minting one
    # synthetic "primary" leg per broker (the old bridge's behavior).
    specs = [
        _fake_spec("Public", ["primary"]),
        _fake_spec("Robinhood", ["taxable", "ira"]),
    ]
    servers = {s.name: InProcessBroker(s, core=core) for s in specs}
    return ExecutionEngine(broker_servers=servers, core=core, provider=PermissiveAccountStatusProvider())


def _propose(engine: ExecutionEngine, **over) -> dict:
    kwargs = dict(
        ticker="XYZ", qty=3, side="buy", brokers=["Public", "Robinhood"],
        price=None, dry_run=False,
    )
    kwargs.update(over)
    return asyncio.run(engine.propose_order(**kwargs))


def test_propose_order_intent_uses_real_discovered_accounts(engine: ExecutionEngine):
    out = _propose(engine)

    # Real discovered accounts — Robinhood's two accounts BOTH become legs,
    # unlike the old bridge's one-synthetic-"primary"-leg-per-broker.
    assert out["accounts_by_broker"] == {
        "Public": ["primary"],
        "Robinhood": ["taxable", "ira"],
    }
    assert out["leg_count"] == 3
    assert (out["side"], out["qty"], out["ticker"], out["price"]) == ("buy", 3, "XYZ", None)


def test_propose_order_binds_dry_run_from_caller(engine: ExecutionEngine):
    # ADR 0006 fix: dry_run is bound from the caller's propose_order argument,
    # not hardcoded False as the retired cli_bridge did.
    assert _propose(engine, dry_run=True)["dry_run"] is True
    assert _propose(engine, dry_run=False)["dry_run"] is False


def test_a_market_order_is_valued_at_zero_dollars(engine: ExecutionEngine):
    """Pins current behaviour, which is an OPEN safety question
    (docs/refactor/untangle-log.md, OPEN 2): a market order has no reference
    price, so it is estimated at $0 and never counts toward the per-order or
    daily USD caps. A limit order is valued at its price."""
    assert _propose(engine, side="sell", brokers=["Public"])["estimated_usd"] == 0.0
    assert _propose(engine, side="sell", brokers=["Public"], qty=2, price=5.0)[
        "estimated_usd"
    ] == 10.0
