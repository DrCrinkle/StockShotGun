"""record_rsa_trade — the MCP router's ledger write for a buy an agent made
through `propose_order`/`execute_order` (spec Task 1 of
specs/rsa-agent-operator-plan.md).

`run_sweep` and `sell_arrived` key off `rsa_trades`/`rsa_positions` rows.
This tool and the order-submission flow's `record_buy` both write them
through `RsaService.record_trade`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from execution.in_process import InProcessBroker
from rsa_domain.ledger import RsaStore
from rsa_domain.sweep import SweepStatus
from harness import fake_broker, make_core, rsa_router, seed_trade


@pytest.fixture
def router_and_db(tmp_path: Path) -> tuple[ExecutionEngine, Path]:
    db_path = tmp_path / "automation.sqlite3"
    core = make_core(tmp_path)
    router = rsa_router(
        broker_servers={},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        store_path=str(db_path),
    )
    return router, db_path


def _leg(broker: str, account_id: str, ok: bool = True) -> dict[str, Any]:
    return {
        "broker": broker,
        "account_id": account_id,
        "ok": ok,
        "dry_run": False,
        "idempotency_key": f"{broker}-{account_id}-key",
        "reason": None if ok else "insufficient_shares",
        "detail": "" if ok else "not enough shares available",
    }


def _execution(
    results: list[dict[str, Any]],
    *,
    qty: float = 1,
    dry_run: bool = False,
    ticker: str = "AREB",
) -> dict[str, Any]:
    ok_count = sum(1 for r in results if r.get("ok"))
    return {
        "ticker": ticker,
        "side": "buy",
        "qty": qty,
        "dry_run": dry_run,
        "results": results,
        "success_count": ok_count,
        "failure_count": len(results) - ok_count,
    }


def test_happy_path_creates_trade_and_positions(router_and_db):
    router, db_path = router_and_db
    execution = _execution(
        [
            _leg("Fennel", "acct1"),
            _leg("Fennel", "acct2"),
            _leg("Public", "primary"),
        ],
        qty=1,
    )

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB",
        split_ratio="1:25",
        expected_split_date="2026-05-15",
        execution=execution,
    ))

    assert out["ok"] is True
    assert out["position_count"] == 3
    assert isinstance(out["trade_id"], int)
    assert set(out.keys()) == {"ok", "trade_id", "position_count"}

    store = RsaStore(str(db_path))
    trade_row = store.get_trade(out["trade_id"])
    positions = store.list_positions(out["trade_id"])
    store.close()

    assert trade_row["ticker"] == "AREB"
    assert trade_row["split_ratio"] == "1:25"
    assert trade_row["expected_split_date"] == "2026-05-15"
    assert trade_row["signal_id"] is None
    assert len(positions) == 3
    keyed = {(p["broker"], p["account_id"]): p["pre_split_qty"] for p in positions}
    assert keyed == {
        ("Fennel", "acct1"): 1,
        ("Fennel", "acct2"): 1,
        ("Public", "primary"): 1,
    }


def test_dry_run_execution_is_refused_and_writes_nothing(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")], dry_run=True)

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))

    assert out["ok"] is False
    assert "rehearsal" in out["error"] or "dry" in out["error"].lower()

    store = RsaStore(str(db_path))
    assert store.list_trades() == []
    store.close()


def test_zero_ok_legs_is_refused_and_writes_nothing(router_and_db):
    router, db_path = router_and_db
    execution = _execution(
        [
            _leg("Fennel", "acct1", ok=False),
            _leg("Public", "primary", ok=False),
        ]
    )

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))

    assert out["ok"] is False
    assert set(out.keys()) == {"ok", "error"}
    assert "zero" in out["error"] or "nothing" in out["error"].lower()

    store = RsaStore(str(db_path))
    assert store.list_trades() == []
    store.close()


def test_failed_legs_excluded_from_positions(router_and_db):
    router, db_path = router_and_db
    execution = _execution(
        [
            _leg("Fennel", "acct1", ok=True),
            _leg("Public", "primary", ok=True),
            _leg("Tradier", "primary", ok=False),
        ]
    )

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))

    assert out["ok"] is True
    assert out["position_count"] == 2

    store = RsaStore(str(db_path))
    positions = store.list_positions(out["trade_id"])
    store.close()
    brokers = {p["broker"] for p in positions}
    assert brokers == {"Fennel", "Public"}


def test_signal_id_optional_and_recorded_when_given(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")])

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution, signal_id=42
    ))

    assert out["ok"] is True
    store = RsaStore(str(db_path))
    trade_row = store.get_trade(out["trade_id"])
    store.close()
    assert trade_row["signal_id"] == 42


def test_duplicate_call_with_same_execution_is_rejected(router_and_db):
    """Guard: a second call carrying an identical execution (same ticker,
    ratio, and (broker, account_id, qty) leg set) against an OPEN trade
    (nothing sold yet) must not silently mint a second trade_id."""
    router, db_path = router_and_db
    execution = _execution(
        [_leg("Fennel", "acct1"), _leg("Public", "primary")]
    )

    first = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert first["ok"] is True

    second = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert second["ok"] is False
    assert "duplicate" in second["error"].lower()
    assert second.get("trade_id") == first["trade_id"]

    store = RsaStore(str(db_path))
    trades = store.list_trades()
    store.close()
    assert len(trades) == 1


def test_second_buy_after_first_trade_fully_sold_is_not_a_duplicate(
    router_and_db,
):
    """A legitimate second play of the same ticker/ratio, made after the
    first trade's positions were already sold, is a fresh buy — not a
    re-submission of the old one — and must be allowed."""
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")])

    first = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert first["ok"] is True

    store = RsaStore(str(db_path))
    positions = store.list_positions(first["trade_id"])
    store.record_sweep(
        position_id=positions[0]["id"],
        status=SweepStatus.SHARE_ARRIVED,
        observed_qty=1,
        expected_post_qty=1,
        observed_at="2026-05-20T00:00:00",
    )
    store.mark_sold(positions[0]["id"], sold_at="2026-06-01T00:00:00")
    store.close()

    replay = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert not replay["ok"] and replay["trade_id"] == first["trade_id"]

    execution["results"][0]["idempotency_key"] = "second-buy"
    second = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert second["ok"] is True
    assert second["trade_id"] != first["trade_id"]

    store = RsaStore(str(db_path))
    trades = store.list_trades()
    store.close()
    assert len(trades) == 2


def test_distinct_executions_can_have_identical_open_positions(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")])
    for key in ("buy-one", "buy-two"):
        execution["results"][0]["idempotency_key"] = key
        out = asyncio.run(router.record_rsa_trade(
            ticker="AREB", split_ratio="1:25", execution=execution
        ))
        assert out["ok"], out
    store = RsaStore(str(db_path))
    assert len(store.list_trades()) == 2
    store.close()


@pytest.mark.parametrize("invalid", ["sell", "dry_leg", "truthy_failure"])
def test_only_successful_live_buy_legs_enter_the_ledger(router_and_db, invalid):
    router, db_path = router_and_db
    leg = _leg("Fennel", "acct1")
    execution = _execution([leg])
    if invalid == "sell":
        execution["side"] = "sell"
    elif invalid == "dry_leg":
        leg["dry_run"] = True
    else:
        leg["ok"] = "false"
    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert not out["ok"]
    store = RsaStore(str(db_path))
    assert not store.list_trades()
    store.close()


@pytest.mark.parametrize("scoped", [True, False])
def test_sell_arrived_respects_a_sold_sibling_even_when_its_holding_is_visible(tmp_path, scoped):
    db = tmp_path / "ledger.db"
    trade_id, (sold, _) = seed_trade(db, "AREB", "1:25", [("Test", a, 25) for a in ("A", "B")])
    store = RsaStore(str(db))
    store.record_sweep(sold, SweepStatus.SHARE_ARRIVED, 1, 1, "2026-05-01T00:00:00")
    store.mark_sold(sold, "2026-05-02T00:00:00")
    store.close()

    async def accounts():
        return ["A", "B"]

    async def holdings(ticker=None):
        return {a: [{"symbol": "AREB", "quantity": 1}] for a in ("A", "B")}

    async def trade(*args, **kwargs):
        pytest.fail("the router should only propose")

    spec = fake_broker("Test", trade_fn=trade, holdings_fn=holdings,
                       list_accounts_fn=accounts if scoped else None, account_scoped=scoped)
    core = make_core(tmp_path)
    router = rsa_router(broker_servers={"Test": InProcessBroker(spec, core=core)}, core=core,
                        provider=PermissiveAccountStatusProvider(), store_path=str(db))
    out = asyncio.run(router.sell_arrived(trade_id, price=5))
    if scoped:
        assert out["proposals"][0]["legs"] == [{"broker": "Test", "account_id": "B"}]
    else:
        assert not out["ok"] and not out.get("proposals")


def test_bad_expected_split_date_is_refused_and_writes_nothing(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")])

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB",
        split_ratio="1:25",
        expected_split_date="05/15/2026",
        execution=execution,
    ))

    assert out["ok"] is False
    assert "expected_split_date" in out["error"]
    assert "05/15/2026" in out["error"]

    store = RsaStore(str(db_path))
    assert store.list_trades() == []
    store.close()


def test_good_iso_expected_split_date_still_lands(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")])

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB",
        split_ratio="1:25",
        expected_split_date="2026-05-15",
        execution=execution,
    ))

    assert out["ok"] is True
    store = RsaStore(str(db_path))
    trade_row = store.get_trade(out["trade_id"])
    store.close()
    assert trade_row["expected_split_date"] == "2026-05-15"


def test_fractional_qty_is_refused_and_writes_nothing(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")], qty=1.5)

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))

    assert out["ok"] is False
    assert "1.5" in out["error"]

    store = RsaStore(str(db_path))
    assert store.list_trades() == []
    store.close()


def test_whole_number_float_qty_is_accepted(router_and_db):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")], qty=2.0)

    out = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))

    assert out["ok"] is True
    store = RsaStore(str(db_path))
    positions = store.list_positions(out["trade_id"])
    store.close()
    assert positions[0]["pre_split_qty"] == 2


def test_partially_sold_same_key_trade_is_still_a_duplicate(router_and_db):
    """The duplicate guard blocks until ALL positions of the open trade are
    sold — a trade with even one unsold position is still OPEN, so an
    identical re-submission must still be refused."""
    router, db_path = router_and_db
    execution = _execution(
        [_leg("Fennel", "acct1"), _leg("Public", "primary")]
    )

    first = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert first["ok"] is True

    store = RsaStore(str(db_path))
    positions = store.list_positions(first["trade_id"])
    # Sell only ONE of the two positions — the trade is partially sold,
    # not fully sold, so it must remain OPEN for duplicate-blocking purposes.
    store.record_sweep(
        position_id=positions[0]["id"],
        status=SweepStatus.SHARE_ARRIVED,
        observed_qty=1,
        expected_post_qty=1,
        observed_at="2026-05-20T00:00:00",
    )
    store.mark_sold(positions[0]["id"], sold_at="2026-06-01T00:00:00")
    store.close()

    second = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert second["ok"] is False
    assert "duplicate" in second["error"].lower()
    assert second.get("trade_id") == first["trade_id"]

    store = RsaStore(str(db_path))
    trades = store.list_trades()
    store.close()
    assert len(trades) == 1


def test_ticker_mismatch_between_argument_and_execution_is_refused(
    router_and_db,
):
    router, db_path = router_and_db
    execution = _execution([_leg("Fennel", "acct1")], ticker="AREB")

    out = asyncio.run(router.record_rsa_trade(
        ticker="OTHER", split_ratio="1:25", execution=execution
    ))

    assert out["ok"] is False
    assert "AREB" in out["error"]
    assert "OTHER" in out["error"]

    store = RsaStore(str(db_path))
    assert store.list_trades() == []
    store.close()


def test_ticker_is_normalized_to_upper_for_dedup_and_storage(router_and_db):
    """A lowercase ticker arg must be normalized before it's used for dedup
    or storage — otherwise "areb" vs "AREB" passes the case-insensitive
    mismatch gate but escapes the (case-sensitive) dedup comparison and
    persists a non-canonical symbol."""
    router, db_path = router_and_db
    execution = _execution(
        [_leg("Fennel", "acct1"), _leg("Public", "primary")], ticker="AREB"
    )

    first = asyncio.run(router.record_rsa_trade(
        ticker="areb", split_ratio="1:25", execution=execution
    ))
    assert first["ok"] is True

    second = asyncio.run(router.record_rsa_trade(
        ticker="AREB", split_ratio="1:25", execution=execution
    ))
    assert second["ok"] is False
    assert "duplicate" in second["error"].lower()
    assert second.get("trade_id") == first["trade_id"]

    store = RsaStore(str(db_path))
    trades = store.list_trades()
    trade_row = store.get_trade(first["trade_id"])
    store.close()
    assert len(trades) == 1
    assert trade_row["ticker"] == "AREB"


