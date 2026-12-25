"""Golden tests for the `automate` path (`cli.automate.run_automate`).

Due buy signals and pending sell triggers from the recap store become
orders; every order is proposed before any executes, the first gate
rejection aborts the run, an execute-time rejection raises
FULL_BROKER_FAILURE, and a signal is marked executed as soon as the order
that completes it has executed, so an abort later in the run never leaves a
placed order to be re-placed on the next run.

Driven in-process against a real recap store in a temp database, with a
`Brokerage` holding the shared `FakeEngine`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from cli.automate import run_automate
from cli.common import Brokerage
from cli_runtime import CliRuntimeError, ExitCode
from engine_fake import FakeEngine
from enforcement import GateError
from harness import rows
from execution.ports import ExecutionResult, PlaceResult
from rsa_domain.recap import AutomationRecapStore

BANNER = "DRY RUN — full pipeline rehearsal, no orders placed"


def _ctx(**over):
    base = dict(output_format="json", mock_brokers=False, dry_run=False)
    base.update(over)
    return SimpleNamespace(**base)


async def _no_sessions(brokers):
    return None


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "automation.sqlite3")


@pytest.fixture
def recap_file(tmp_path):
    path = tmp_path / "recap.txt"
    path.write_text("no signals here", encoding="utf-8")
    return str(path)


def _seed_buys(db, *tickers):
    store = AutomationRecapStore(db)
    for ticker in tickers:
        store.conn.execute(
            "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
            " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (ticker, None, "1:10", 1, "", f"k-{ticker}", "pending",
             datetime.now().isoformat()),
        )
    store.conn.commit()
    store.close()


def _seed_sell(db, ticker, brokers_json='["Public"]'):
    store = AutomationRecapStore(db)
    store.conn.execute(
        "INSERT INTO pending_sell_triggers(ticker, reason, brokers_json, source_hash,"
        " status, created_at) VALUES (?,?,?,?,?,?)",
        (ticker, "stock back", brokers_json, f"h-{ticker}", "pending",
         datetime.now().isoformat()),
    )
    store.conn.commit()
    store.close()


def _statuses(db, table):
    store = AutomationRecapStore(db)
    rows = store.conn.execute(f"SELECT id, status FROM {table} ORDER BY id").fetchall()
    store.close()
    return {row["id"]: row["status"] for row in rows}


def _automate(recap_file, db, engine, context=None, broker=("Public",), default_qty=1):
    args = SimpleNamespace(
        recap_file=recap_file,
        db_path=db,
        today_mmdd=None,
        default_qty=default_qty,
        order_limit=['sell:KAPA=1'],
        broker=list(broker) if broker else None,
    )
    return asyncio.run(
        run_automate(
            args,
            parser=None,
            context=context or _ctx(),
            brokerage=Brokerage(engine=engine, init_sessions=_no_sessions),
        )
    )


def _rejection(pid):
    return ExecutionResult.rejected(
        pid, False, "proposal_not_found", f"no proposal with id {pid}"
    )


def _legs(pid, ticker, side, legs):
    return ExecutionResult(
        proposal_id=pid,
        dry_run=False,
        ticker=ticker,
        side=side,
        qty=1,
        legs=tuple(
            PlaceResult(broker=broker, account_id=account_id, ok=ok, dry_run=False,
                        idempotency_key=f"k-{pid}-{account_id}",
                        reason=None if ok else "boom",
                        detail="placed" if ok else "broker error")
            for broker, account_id, ok in legs
        ),
    )


def test_automate_proposes_and_executes_a_due_buy(recap_file, db):
    _seed_buys(db, "TSLA")
    engine = FakeEngine()
    exit_code, data = _automate(recap_file, db, engine)

    assert engine.calls_to("propose_order")[0]["dry_run"] is False
    assert engine.calls_to("execute_order")[0]["dry_run"] is False
    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 1
    assert data["executed_buy_signals"] == [1]
    assert _statuses(db, "buy_signals") == {1: "executed"}


def test_a_mock_run_reaches_no_broker_and_marks_nothing_executed(recap_file, db):
    _seed_buys(db, "TSLA")
    _seed_sell(db, "AREB")
    args = SimpleNamespace(
        recap_file=recap_file, db_path=db, today_mmdd=None, default_qty=1, broker=["Public"]
    )

    # No brokerage handed in: the command selects the mock one itself.
    exit_code, data = asyncio.run(
        run_automate(args, parser=None, context=_ctx(mock_brokers=True))
    )

    assert exit_code == ExitCode.SUCCESS
    assert data["dry_run"] is True
    assert data["generated_orders"] == 2  # the buy, and the sell of the mock share
    assert data["results"]["successful"] == 2
    assert data["executed_buy_signals"] == []
    assert data["executed_sell_triggers"] == []
    assert _statuses(db, "buy_signals") == {1: "pending"}
    assert _statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_automate_aborts_wholesale_on_first_gate_rejection(recap_file, db):
    _seed_buys(db, "TSLA")
    gate_err = GateError("frozen ticker")
    gate_err.reason = "frozen_ticker"
    engine = FakeEngine(proposals=[gate_err])

    with pytest.raises(CliRuntimeError) as excinfo:
        _automate(recap_file, db, engine)

    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert engine.calls_to("execute_order") == []
    assert _statuses(db, "buy_signals") == {1: "pending"}


def test_automate_execute_rejection_raises_full_broker_failure(recap_file, db):
    _seed_buys(db, "TSLA")
    engine = FakeEngine(executions=[_rejection("p1")])

    with pytest.raises(CliRuntimeError) as excinfo:
        _automate(recap_file, db, engine)

    assert excinfo.value.exit_code == ExitCode.FULL_BROKER_FAILURE
    assert _statuses(db, "buy_signals") == {1: "pending"}


def test_automate_dry_run_is_a_rehearsal_that_marks_nothing(recap_file, db):
    _seed_buys(db, "TSLA")
    engine = FakeEngine()
    exit_code, data = _automate(recap_file, db, engine, _ctx(dry_run=True))

    assert engine.calls_to("propose_order")[0]["dry_run"] is True
    assert engine.calls_to("execute_order")[0]["dry_run"] is True
    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 1
    assert data["messages"].count(BANNER) == 1
    assert _statuses(db, "buy_signals") == {1: "pending"}


def test_automate_dry_run_banner_prints_once_in_text_mode(recap_file, db, capsys):
    _seed_buys(db, "TSLA")
    _automate(recap_file, db, FakeEngine(), _ctx(dry_run=True, output_format="text"))
    assert capsys.readouterr().out.count(BANNER) == 1


def test_automate_marks_completed_signal_before_mid_batch_abort(recap_file, db):
    """Order 1 placed before order 2's execution was rejected: order 1's
    signal must already be marked, or the next run places it again."""
    _seed_buys(db, "TSLA", "AAPL")
    engine = FakeEngine(executions=[None, _rejection("p2")])

    with pytest.raises(CliRuntimeError) as excinfo:
        _automate(recap_file, db, engine)

    assert excinfo.value.exit_code == ExitCode.FULL_BROKER_FAILURE
    details = excinfo.value.details
    assert details["completed_orders"] == 1
    assert details["completed_results"]["successful"] == 1
    assert details["completed_results"]["failed"] == 0
    assert _statuses(db, "buy_signals") == {1: "executed", 2: "pending"}


def test_automate_marks_completed_signal_before_a_later_order_raises(recap_file, db):
    """Same guarantee when a later execute_order raises instead of rejecting."""
    _seed_buys(db, "TSLA", "AAPL")
    engine = FakeEngine(executions=[None, RuntimeError("proposal store unreachable")])

    with pytest.raises(RuntimeError):
        _automate(recap_file, db, engine)

    assert _statuses(db, "buy_signals") == {1: "executed", 2: "pending"}


def test_automate_marks_a_signal_whose_legs_carry_real_account_ids(recap_file, db):
    """Final-review C2: completion is judged on bare broker names from the
    raw legs, never on rendered `Broker:acct` labels."""
    _seed_buys(db, "TSLA")
    engine = FakeEngine(
        executions=[_legs("p1", "TSLA", "buy", [("Public", "acctA", True), ("Public", "acctB", True)])]
    )
    exit_code, data = _automate(recap_file, db, engine)

    assert exit_code == ExitCode.SUCCESS
    assert data["executed_buy_signals"] == [1]


def test_automate_does_not_mark_a_signal_when_every_leg_failed(recap_file, db):
    _seed_buys(db, "TSLA")
    engine = FakeEngine(
        executions=[_legs("p1", "TSLA", "buy", [("Public", "acctA", False), ("Public", "acctB", False)])]
    )
    _, data = _automate(recap_file, db, engine)

    assert data["executed_buy_signals"] == []
    assert _statuses(db, "buy_signals") == {1: "pending"}


def test_automate_marks_a_signal_when_at_least_one_leg_succeeded(recap_file, db):
    _seed_buys(db, "TSLA")
    engine = FakeEngine(
        executions=[_legs("p1", "TSLA", "buy", [("Public", "acctA", True), ("Public", "acctB", False)])]
    )
    _automate(recap_file, db, engine)

    assert _statuses(db, "buy_signals") == {1: "executed"}


def test_automate_marks_every_signal_on_full_success(recap_file, db):
    _seed_buys(db, "TSLA", "AAPL")
    exit_code, data = _automate(recap_file, db, FakeEngine())

    assert exit_code == ExitCode.SUCCESS
    assert data["executed_buy_signals"] == [1, 2]
    assert _statuses(db, "buy_signals") == {1: "executed", 2: "executed"}


# --------------------------------------------------------------------------
# Sells and account-discovery skips on the unattended path.
# --------------------------------------------------------------------------
PUBLIC_HOLDS_THREE = {"Public": {"acct-1": [{"symbol": "KAPA", "quantity": 3}]}}


def _discovery_proposal(broker="Fennel"):
    return {
        "proposal_id": "p1",
        "estimated_usd": 1.0,
        "leg_count": 1,
        "accounts_by_broker": {"Public": ["primary"]},
        "skipped_brokers": [
            {"broker": broker, "account_id": "", "reason": "account_discovery_failed",
             "detail": f"{broker}: spec is account_scoped but session "
             "yielded no real account_ids"}
        ],
    }


def test_automate_sells_the_held_quantity_and_marks_the_trigger(recap_file, db):
    _seed_sell(db, "KAPA")
    engine = FakeEngine(holdings=PUBLIC_HOLDS_THREE)
    exit_code, data = _automate(recap_file, db, engine)

    assert engine.calls_to("propose_order")[0]["qty"] == 3
    assert engine.calls_to("propose_order")[0]["side"] == "sell"
    assert exit_code == ExitCode.SUCCESS
    assert data["executed_sell_triggers"] == [1]
    assert _statuses(db, "pending_sell_triggers") == {1: "executed"}


def test_automate_defers_a_public_sell_held_outside_the_session(recap_file, db, monkeypatch):
    """Public's pre-flight refuses a SELL outside the regular session; the
    trigger then stays owed at Public for a later run, not executed."""
    import market_hours
    from brokers.public import publicValidate

    monkeypatch.setattr(
        market_hours, "utc_now", lambda: datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc)
    )
    ok, held = asyncio.run(publicValidate({}, "sell", 3, "KAPA", None))
    assert ok is False

    _seed_sell(db, "KAPA")
    engine = FakeEngine(holdings=PUBLIC_HOLDS_THREE, preflight_failures={"Public": held})
    _, data = _automate(recap_file, db, engine)

    assert engine.calls_to("execute_order") == []
    assert data["executed_sell_triggers"] == []
    assert data["still_owed"] == [
        {"kind": "sell", "id": 1, "ticker": "KAPA", "brokers": ["Public"]}
    ]
    assert any("[preflight] ⚠ Public: Public SELL held" in m for m in data["messages"])
    assert _statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_automate_dry_run_sells_the_held_quantity_not_the_default(recap_file, db):
    """A rehearsal must exercise the live path: it used to sell
    `--default-qty` and never read holdings."""
    _seed_sell(db, "KAPA")
    engine = FakeEngine(holdings=PUBLIC_HOLDS_THREE)
    _automate(recap_file, db, engine, _ctx(dry_run=True), default_qty=1)

    assert engine.calls_to("get_holdings") == [{"ticker": "KAPA", "brokers": ["Public"]}]
    assert engine.calls_to("propose_order")[0]["qty"] == 3
    assert _statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_automate_sells_nothing_where_holdings_cannot_be_read(recap_file, db):
    _seed_sell(db, "KAPA")
    engine = FakeEngine()  # no holdings scripted: the read fails
    exit_code, data = _automate(recap_file, db, engine)

    assert engine.calls_to("propose_order") == []
    assert data["generated_orders"] == 0
    assert _statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_automate_buy_is_written_to_the_rsa_ledger(recap_file, db):
    """Automate buys never reached the ledger, so the sweep could not see
    them. The ratio comes from the buy signal that triggered the order."""
    from rsa_domain.service import RsaService

    _seed_buys(db, "TSLA")
    engine = FakeEngine(holdings={"Public": {"acct-1": [{"symbol": "TSLA", "quantity": 1}]}})
    _automate(recap_file, db, engine)

    trade = RsaService(db).trade(1)
    assert trade is not None
    assert (trade.ticker, trade.split_ratio, trade.signal_id) == ("TSLA", "1:10", 1)


def test_automate_surfaces_discovery_skip_on_a_sell_leg(recap_file, db):
    _seed_sell(db, "KAPA")
    engine = FakeEngine(proposals=[_discovery_proposal()], holdings=PUBLIC_HOLDS_THREE)
    exit_code, data = _automate(recap_file, db, engine)

    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 1
    assert data["discovery_skipped"] == [
        {"broker": "Fennel", "reason": "Fennel: spec is account_scoped but session "
         "yielded no real account_ids"}
    ]
    assert data["results"]["skipped"] == 1
    discovery_lines = [m for m in data["messages"] if "[discovery]" in m]
    assert len(discovery_lines) == 1
    assert all(word in discovery_lines[0] for word in ("Fennel", "SELL", "KAPA"))


def test_automate_discovery_skip_reaches_stdout_in_text_mode(recap_file, db, capsys):
    _seed_buys(db, "TSLA")
    engine = FakeEngine(proposals=[_discovery_proposal()])
    _automate(recap_file, db, engine, _ctx(output_format="text"))

    out = capsys.readouterr().out
    assert "[discovery] ⚠ Fennel skipped" in out
    assert "no real account_ids" in out


# --------------------------------------------------------------------------
# The recap goes through the same ingestion as the MCP `recap_ingest` tool.
# --------------------------------------------------------------------------
WATCHLIST_RECAP = """\
-RESEARCH POSTED-
-09/02-
ABCD - filed 8-K
-TBA-
ENZN - OTC - 1:100 merger
"""


def test_automate_says_when_a_buy_has_an_unreadable_date(tmp_path, db):
    recap = tmp_path / "recap.txt"
    recap.write_text("-UPCOMING BUYS-\n-9/31-\nZOOZ - 1:20\n", encoding="utf-8")
    engine = FakeEngine()

    exit_code, data = _automate(str(recap), db, engine)

    assert exit_code == ExitCode.SUCCESS
    assert engine.calls_to("propose_order") == []
    assert any("BUY ZOOZ: the recap date '9/31' cannot be read" in line for line in data["messages"])


def test_automate_stores_every_recap_tier(tmp_path, db):
    recap = tmp_path / "recap.txt"
    recap.write_text(WATCHLIST_RECAP, encoding="utf-8")

    exit_code, data = _automate(str(recap), db, FakeEngine())

    assert exit_code == ExitCode.SUCCESS
    assert data["generated_orders"] == 0
    assert data["ingestion"] == {
        "new_buy_signals": 0,
        "new_sell_triggers": 0,
        "new_research": 1,
        "new_tba": 1,
    }
    research = rows(db, "SELECT ticker FROM research_signals WHERE status = 'active'")
    tba = rows(db, "SELECT ticker, ratio FROM tba_candidates WHERE status = 'active'")
    assert [r["ticker"] for r in research] == ["ABCD"]
    assert [(r["ticker"], r["ratio"]) for r in tba] == [("ENZN", "1:100")]


# Robinhood and Fennel place one order per named account. A sell sized to the
# broker total and sent with no account went to every account, each leg
# carrying the total: an oversell, and a sell from accounts holding none.


def _robinhood_holds(**by_account):
    return {
        "Robinhood": {
            account: [{"symbol": "KAPA", "quantity": qty}] for account, qty in by_account.items()
        }
    }


def _sell_proposals(engine):
    return [(p["qty"], p["accounts"]) for p in engine.calls_to("propose_order")]


def test_scoped_broker_sells_only_the_account_holding_shares(recap_file, db):
    _seed_sell(db, "KAPA", '["Robinhood"]')
    engine = FakeEngine(holdings=_robinhood_holds(R1=1, R2=0))
    exit_code, data = _automate(recap_file, db, engine, broker=None)

    assert _sell_proposals(engine) == [(1, {"Robinhood": ["R1"]})]
    assert exit_code == ExitCode.SUCCESS
    assert data["executed_sell_triggers"] == [1]


def test_scoped_broker_sells_each_account_its_own_quantity(recap_file, db):
    _seed_sell(db, "KAPA", '["Robinhood"]')
    engine = FakeEngine(holdings=_robinhood_holds(R1=3, R2=2))
    _automate(recap_file, db, engine, broker=None)

    assert _sell_proposals(engine) == [(3, {"Robinhood": ["R1"]}), (2, {"Robinhood": ["R2"]})]


def test_scoped_broker_sells_whole_shares_per_account(recap_file, db):
    # Half a share in each of two accounts is no whole share anywhere.
    _seed_sell(db, "KAPA", '["Robinhood"]')
    engine = FakeEngine(holdings=_robinhood_holds(R1=0.5, R2=1.5))
    _automate(recap_file, db, engine, broker=None)

    assert _sell_proposals(engine) == [(1, {"Robinhood": ["R2"]})]


def test_blind_broker_cannot_broadcast_unequal_holdings(recap_file, db):
    _seed_sell(db, "KAPA")
    engine = FakeEngine(
        holdings={
            "Public": {
                "a1": [{"symbol": "KAPA", "quantity": 3}],
                "a2": [{"symbol": "KAPA", "quantity": 2}],
            }
        }
    )
    _automate(recap_file, db, engine)

    assert _sell_proposals(engine) == []
    assert _statuses(db, 'pending_sell_triggers') == {1: 'pending'}
    engine.holdings['Public']['a2'][0]['quantity'] = 3
    _automate(recap_file, db, engine)
    assert _sell_proposals(engine) == [(3, None)]


def test_automate_preserves_terms_of_due_signal(recap_file, db):
    from datetime import timedelta
    from rsa_domain.service import RsaService

    _seed_buys(db, 'XYZ')
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).strftime('%m/%d')
    service = RsaService(db)
    service.ingest_recap(f'-UPCOMING BUYS-\n-{tomorrow}-\nXYZ - 1:20 - round 2', now)
    _, data = _automate(recap_file, db, FakeEngine())
    assert data['executed_buy_signals'] == [1]
    [trade] = service.status().trades
    assert (trade.split_ratio, trade.signal_id, trade.expected_split_date) == ('1:10', 1, None)


def test_trigger_stays_pending_until_every_scoped_account_sold(recap_file, db):
    _seed_sell(db, "KAPA", '["Robinhood"]')
    engine = FakeEngine(
        holdings=_robinhood_holds(R1=3, R2=2),
        executions=[
            _legs("p1", "KAPA", "sell", [("Robinhood", "R1", True)]),
            _legs("p2", "KAPA", "sell", [("Robinhood", "R2", False)]),
        ],
    )
    exit_code, data = _automate(recap_file, db, engine, broker=None)

    assert exit_code == ExitCode.PARTIAL_BROKER_FAILURE
    assert data["executed_sell_triggers"] == []
    assert _statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_scoped_sell_through_the_real_engine_places_once_per_holding_account(
    recap_file, db, tmp_path
):
    """Holdings account ids must be ids the engine's account discovery
    accepts, or the real engine refuses the order at propose."""
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import InProcessBroker
    from harness import fake_broker, make_core

    placed: list[tuple[str, float]] = []

    async def trade(side, qty, ticker, price, account_id=None):
        placed.append((account_id, qty))
        return True

    async def holdings(ticker=None):
        return {"R1": [{"symbol": "KAPA", "quantity": 1}], "R2": []}

    async def accounts():
        return ["R1", "R2"]

    core = make_core(tmp_path)
    robinhood = fake_broker(
        "Robinhood",
        trade_fn=trade,
        holdings_fn=holdings,
        list_accounts_fn=accounts,
        account_scoped=True,
    )
    engine = ExecutionEngine(
        broker_servers={"Robinhood": InProcessBroker(robinhood, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    _seed_sell(db, "KAPA", '["Robinhood"]')
    exit_code, data = _automate(recap_file, db, engine, broker=None)

    assert placed == [("R1", 1)]
    assert exit_code == ExitCode.SUCCESS
    assert data["executed_sell_triggers"] == [1]
