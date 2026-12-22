"""`sell_arrived` on an account-blind broker.

Recording a blind buy expands its one leg into one ledger position per
account that holds the shares, so the sweep can see each account. A blind
trade fn cannot sell in one account, though: it places the same order in
every account on the login. So the expanded positions must become ONE blind
sell leg, of the quantity each account holds, and only when that cannot sell
more than the play bought; otherwise they are refused, never guessed at.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from agentic.router.rsa_tools import RsaTools
from execution.engine import PermissiveAccountStatusProvider
from execution.in_process import InProcessBroker
from harness import fake_broker, make_core, rsa_router, seed_trade


def _blind_engine(
    tmp_path: Path, held: dict[str, float], ledger: dict[str, int]
) -> tuple[RsaTools, int, list[tuple[Any, ...]]]:
    """A blind broker "Blind" whose accounts hold `held` (account -> shares
    of TSLA), and a 1:25 trade whose ledger has `ledger` (account ->
    pre-split qty) there."""
    calls: list[tuple[Any, ...]] = []

    async def trade(side, qty, ticker, price, **kwargs):
        calls.append((side, qty, ticker, price, kwargs))
        return True

    async def holdings(ticker=None):
        return {
            account: [{"symbol": "TSLA", "quantity": qty}]
            for account, qty in held.items()
            if ticker in (None, "TSLA")
        }

    db_path = tmp_path / "rsa.sqlite3"
    trade_id, _ = seed_trade(
        db_path,
        "TSLA",
        "1:25",
        [("Blind", account, pre_split_qty) for account, pre_split_qty in ledger.items()],
        expected_split_date=(date.today() - timedelta(days=30)).isoformat(),
    )

    core = make_core(tmp_path)
    spec = fake_broker("Blind", trade_fn=trade, holdings_fn=holdings)
    engine = rsa_router(
        broker_servers={"Blind": InProcessBroker(spec, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        store_path=str(db_path),
    )
    return engine, trade_id, calls


def test_unrecorded_empty_sibling_blocks_a_blind_sale(tmp_path: Path):
    engine, trade_id, calls = _blind_engine(tmp_path, {'A': 1, 'B': 0}, {'A': 25})
    out = asyncio.run(engine.sell_arrived(trade_id, price=10.0))
    assert not out['ok'] and not out.get('proposals')
    assert calls == []


def test_expanded_positions_sell_as_one_blind_leg(tmp_path: Path):
    engine, trade_id, calls = _blind_engine(
        tmp_path, {"acc1": 4.0, "acc2": 4.0}, {"acc1": 100, "acc2": 100}
    )

    out = asyncio.run(engine.sell_arrived(trade_id, price=10.0))

    assert out["ok"], out
    [proposal] = out["proposals"]
    assert proposal["qty"] == 4.0
    assert proposal["legs"] == [{"broker": "Blind", "account_id": "primary"}]
    assert "not_proposed" not in out

    result = asyncio.run(
        engine.engine.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    assert (result["success_count"], result["failure_count"]) == (1, 0)
    # One order, no account named: the broker sells 4 in each account itself.
    assert calls == [("sell", 4.0, "TSLA", 10.0, {})]


def test_accounts_holding_different_quantities_are_refused(tmp_path: Path):
    engine, trade_id, calls = _blind_engine(
        tmp_path, {"acc1": 4.0, "acc2": 3.0}, {"acc1": 100, "acc2": 75}
    )

    out = asyncio.run(engine.sell_arrived(trade_id, price=10.0))

    assert out["ok"] is False
    assert out["proposals"] == []
    assert {(r["account_id"], r["reason"]) for r in out["not_proposed"]} == {
        ("acc1", "blind_broker_accounts_hold_different_quantities"),
        ("acc2", "blind_broker_accounts_hold_different_quantities"),
    }
    assert calls == []


def test_a_position_that_has_not_arrived_holds_back_the_whole_broker(tmp_path: Path):
    # acc2's share has not arrived: a blind sell would hit acc2 too.
    engine, trade_id, calls = _blind_engine(
        tmp_path, {"acc1": 4.0}, {"acc1": 100, "acc2": 100}
    )

    out = asyncio.run(engine.sell_arrived(trade_id, price=10.0))

    assert out["ok"] is False
    assert out["proposals"] == []
    assert out["not_proposed"] == [
        {
            "broker": "Blind",
            "account_id": "acc1",
            "symbol": "TSLA",
            "observed_qty": 4.0,
            "reason": "blind_broker_positions_not_all_arrived",
        }
    ]
    assert calls == []
