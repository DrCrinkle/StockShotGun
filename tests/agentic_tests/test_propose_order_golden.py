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
        price=5.0, dry_run=False,
    )
    kwargs.update(over)
    return asyncio.run(engine.propose_order(**kwargs))


def test_missing_account_evidence_cannot_default_to_unlimited_cash(tmp_path, broker_sessions):
    from enforcement import GateError

    broker_sessions['Fennel'] = {'account_ids': ['A']}
    engine = ExecutionEngine.from_all_brokers(core=make_core(tmp_path))
    with pytest.raises(GateError, match='unavailable'):
        _propose(engine, brokers=['Fennel'])


def test_an_omitted_execute_mode_cannot_consume_a_live_plan(engine):
    plan = _propose(engine, brokers=['Public'])
    result = asyncio.run(engine.execute_order(proposal_id=plan['proposal_id']))
    assert result.is_rejected and result.rejection_reason == 'dry_run_mismatch'
    assert not engine.core.proposal_store.conn.execute(
        'SELECT count(*) FROM leg_proposals WHERE consumed_at IS NOT NULL'
    ).fetchone()[0]


def test_live_snapshot_filters_ineligible_accounts_and_reconciles(tmp_path, monkeypatch, broker_sessions):
    from types import SimpleNamespace
    from brokers import tastytrade
    from enforcement import GateError
    from rsa_domain.ledger import RsaStore

    class Account:
        margin_or_cash = 'Cash'

        def __init__(self, name, cash, count, shares):
            self.account_number, self.cash, self.count, self.shares = name, cash, count, shares

        async def get_balances(self, session):
            return SimpleNamespace(account_number=self.account_number, cash_balance=self.cash,
                                   cash_available_to_withdraw=self.cash, available_trading_funds=self.cash,
                                   pending_cash=0)

        async def get_trading_status(self, session):
            return SimpleNamespace(account_number=self.account_number, day_trade_count=self.count,
                                   is_closed=False, is_frozen=False, is_closing_only=False)

        async def get_positions(self, session):
            return [SimpleNamespace(symbol='XYZ', quantity=self.shares, quantity_direction='Long',
                                    average_open_price=1, close_price=1)]

    accounts = [Account('eligible', 16, 1, 2), Account('short', 14, 0, 0),
                Account('limit', 500, 4, 0), Account('missing', 100, None, 0)]
    async def fetch(session, account_number=None):
        if account_number is None:
            return accounts
        return next(a for a in accounts if a.account_number == account_number)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    broker_sessions['TastyTrade'] = {'client_session': object(), 'account_ids': [a.account_number for a in accounts]}
    db = str(tmp_path / 'positions.sqlite3')
    monkeypatch.setenv('SSG_DB_PATH', db)
    ledger = RsaStore(db)
    ledger.record_trade('XYZ', '1:10', [('TastyTrade', 'eligible', 2)])
    ledger.close()
    from orders.shared_engine import live_engine
    monkeypatch.setenv('SSG_STATE_DIR', str(tmp_path))
    engine = live_engine()
    result = _propose(engine, brokers=['TastyTrade'])
    assert result['accounts_by_broker'] == {'TastyTrade': ['eligible']}
    assert result['leg_count'] == 1 and result['estimated_usd'] == 15
    skipped = {r['account_id']: r['reason'].split(':')[0] for r in result['skipped_brokers']}
    assert skipped == {'short': 'insufficient_settled_cash', 'limit': 'pdt_limit_reached',
                       'missing': 'pdt_status_unavailable'}
    accounts[0].shares = 3
    with pytest.raises(GateError, match='diverge'):
        _propose(engine, brokers=['TastyTrade'])
    accounts[0].shares = 2
    accounts[0].cash = float('nan')
    with pytest.raises(GateError):
        _propose(engine, brokers=['TastyTrade'])


def test_propose_order_intent_uses_real_discovered_accounts(engine: ExecutionEngine):
    out = _propose(engine)

    # Real discovered accounts — Robinhood's two accounts BOTH become legs,
    # unlike the old bridge's one-synthetic-"primary"-leg-per-broker.
    assert out["accounts_by_broker"] == {
        "Public": ["primary"],
        "Robinhood": ["taxable", "ira"],
    }
    assert out["leg_count"] == 3
    assert (out["side"], out["qty"], out["ticker"], out["price"]) == ("buy", 3, "XYZ", 5.0)


def test_propose_order_binds_dry_run_from_caller(engine: ExecutionEngine):
    # ADR 0006 fix: dry_run is bound from the caller's propose_order argument,
    # not hardcoded False as the retired cli_bridge did.
    assert _propose(engine, dry_run=True)["dry_run"] is True
    assert _propose(engine, dry_run=False)["dry_run"] is False


@pytest.mark.parametrize('side', ['buy', 'sell'])
@pytest.mark.parametrize('price', [None, 0, -1, float('nan'), float('inf')])
def test_live_order_requires_a_bounded_price(engine, price, side):
    from enforcement import GateError

    with pytest.raises(GateError):
        _propose(engine, side=side, brokers=['Public'], price=price)
    assert engine.core.proposal_store.conn.execute('SELECT count(*) FROM proposals').fetchone()[0] == 0


def test_market_rehearsal_is_not_a_live_commitment(engine: ExecutionEngine):
    assert _propose(engine, side='sell', brokers=['Public'], dry_run=True, price=None)['dry_run']
    assert not engine.core.proposal_store.live_commitments()
    assert _propose(engine, side="sell", brokers=["Public"], qty=2, price=5.0)[
        "estimated_usd"
    ] == 10.0
