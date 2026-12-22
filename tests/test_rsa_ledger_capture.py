"""RSA ledger capture for every placed buy (`orders.submission.record_buy`).

The ledger used to be written only by the MCP router, then by buy/sell and
batch; automate and TUI buys never reached it, so the sweep could not see
the play. The submission flow now writes it for every surface, into the
run's own store. These tests write a real ledger in a temp database.
"""

import asyncio
from datetime import date, datetime

from execution.ports import ExecutionResult, PlaceResult
from orders.submission import Order, OrderOutcome, ledger_terms, record_buy
from engine_fake import FakeEngine
from rsa_domain.recap import AutomationRecapStore
from rsa_domain.service import RsaService


def _execution(ok=True, dry_run=False):
    return ExecutionResult(
        proposal_id="p",
        dry_run=dry_run,
        ticker="ARTL",
        side="buy",
        qty=1.0,
        legs=tuple(
            PlaceResult(broker=b, account_id=a, ok=ok, dry_run=dry_run, idempotency_key="k")
            for b, a in (("Fennel", "acc1"), ("Public", "primary"))
        ),
    )


def _outcome(action="buy", execution=None, split_ratio="1:100"):
    order = Order(
        action=action,
        quantity=1,
        ticker="ARTL",
        price=None,
        brokers=("Fennel", "Public"),
        split_ratio=split_ratio,
    )
    return OrderOutcome(
        index=0,
        order=order,
        validated=["Fennel", "Public"],
        validation_skipped=[],
        execution=execution if execution is not None else _execution(),
    )


def _record(store_path, outcome):
    messages: list[str] = []
    terms = ledger_terms(outcome.order, store_path)
    asyncio.run(record_buy(FakeEngine(), outcome, terms, store_path, messages.append))
    return messages


def _trades(store_path):
    return RsaService(store_path).status().trades


def test_overlapping_sweeps_report_account_total_not_lot_quantity(tmp_path):
    from orders.rsa_reader import ledger_quantities
    from enforcement import BrokerAccount, GateError
    from rsa_domain.ledger import RsaStore
    from rsa_domain.sweep import SweepStatus
    from enforcement.account_checks import check_reconciliation
    from enforcement.types import OrderIntent, OrderSide
    from enforcement.account_checks import AccountSnapshot
    import pytest

    path = str(tmp_path / 'ledger.db')
    store = RsaStore(path)
    target = BrokerAccount('TastyTrade', 'A')
    for _ in range(2):
        store.record_trade('XYZ', '1:10', [('TastyTrade', 'A', 1)], now=datetime(2026, 1, 1))
    for pid in (1, 2):
        store.record_sweep(pid, SweepStatus.PROCESSING, 2, 1, '2026-01-02T01:00:00')
    store.close()
    recorded = ledger_quantities(path, 'XYZ', (target,))
    assert recorded == {target: 2}
    intent = OrderIntent('XYZ', OrderSide.BUY, 1, (target,), price=5)
    assert not check_reconciliation(intent, AccountSnapshot('XYZ', {target: (100, 0, 2)}), recorded)
    with pytest.raises(GateError, match='diverge'):
        check_reconciliation(intent, AccountSnapshot('XYZ', {target: (100, 0, 4)}), recorded)


def test_a_placed_buy_writes_the_ledger(tmp_path):
    db = str(tmp_path / "automation.sqlite3")
    messages = _record(db, _outcome())

    (trade,) = _trades(db)
    assert (trade.ticker, trade.split_ratio) == ("ARTL", "1:100")
    assert {(p.broker, p.account_id) for p in trade.positions} == {
        ("Fennel", "acc1"), ("Public", "primary"),
    }
    assert any("trade #1" in m for m in messages)


def test_a_sell_never_touches_the_ledger(tmp_path):
    db = str(tmp_path / "automation.sqlite3")
    assert _record(db, _outcome(action="sell")) == []
    assert _trades(db) == []


def test_a_dry_run_is_not_recorded(tmp_path):
    # A rehearsal bought nothing; recording it would fabricate a trade.
    db = str(tmp_path / "automation.sqlite3")
    assert _record(db, _outcome(execution=_execution(dry_run=True))) == []
    assert _trades(db) == []


def test_a_buy_with_every_leg_failed_is_not_recorded(tmp_path):
    db = str(tmp_path / "automation.sqlite3")
    assert _record(db, _outcome(execution=_execution(ok=False))) == []
    assert _trades(db) == []


def test_a_rejected_execution_is_not_recorded(tmp_path):
    db = str(tmp_path / "automation.sqlite3")
    execution = ExecutionResult.rejected("p", False, "proposal_not_found", "gone")
    assert _record(db, _outcome(execution=execution)) == []
    assert _trades(db) == []


def test_a_missing_split_ratio_warns_loudly_and_records_nothing(tmp_path):
    # The failure mode this whole capture exists to prevent must never be silent.
    db = str(tmp_path / "automation.sqlite3")
    joined = " ".join(_record(db, _outcome(split_ratio=None)))

    assert "NOT recorded" in joined
    assert "--split-ratio" in joined
    assert _trades(db) == []


def test_a_ledger_that_cannot_be_opened_is_reported_not_raised(tmp_path):
    # The order is already placed: say so, never raise, and never pass for
    # "no split ratio".
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    messages = _record(str(blocker / "automation.sqlite3"), _outcome(split_ratio=None))

    assert any("placed but RSA ledger write failed" in m for m in messages)
    assert not any("no split ratio" in m for m in messages)


def test_a_duplicate_buy_is_refused_and_said(tmp_path):
    db = str(tmp_path / "automation.sqlite3")
    _record(db, _outcome())
    messages = _record(db, _outcome())

    assert any("not added to the RSA ledger: duplicate" in m for m in messages)
    assert len(_trades(db)) == 1


def test_a_duplicate_under_another_spelling_of_the_ratio_is_refused(tmp_path):
    """Buy signals store a ratio in lowest terms since round 7, so a buy
    recorded as "1 : 100" before the migration and retried after it arrives
    as "1:100": the same split, and still a duplicate."""
    db = str(tmp_path / "automation.sqlite3")
    _record(db, _outcome(split_ratio="1 : 100"))
    messages = _record(db, _outcome(split_ratio="1:100"))

    assert any("not added to the RSA ledger: duplicate" in m for m in messages)
    assert len(_trades(db)) == 1


def _seed_buy(db, ticker, target, ratio, key):
    store = AutomationRecapStore(str(db))
    store.conn.execute(
        "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
        " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (ticker, target, ratio, 1, "", key, "pending", datetime.now().isoformat()),
    )
    store.conn.commit()
    store.close()


def _seed_calendar(db, ticker, ratio, eff):
    store = AutomationRecapStore(str(db))
    now = datetime.now().isoformat()
    store.conn.execute(
        "INSERT INTO calendar_signals(ticker, ratio, effective_date, source,"
        " raw_json, signal_key, status, first_seen, last_seen)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (ticker, ratio, eff, "nasdaq", "{}", f"cal-{ticker}", "new", now, now),
    )
    store.conn.commit()
    store.close()


def _terms(db, ticker):
    return RsaService(str(db)).split_terms(ticker, date.today())


def test_split_ratio_resolves_from_a_pending_buy_signal(tmp_path):
    db = tmp_path / "automation.sqlite3"
    _seed_buy(db, "ARTL", "09/02", "1:150", "k-artl-1")

    terms = _terms(db, "artl")
    assert terms is not None
    assert terms.ratio == "1:150"
    # MM/DD is normalised to ISO for record_rsa_trade's validator.
    assert terms.expected_split_date is not None
    assert terms.expected_split_date.endswith("-09-02")
    date.fromisoformat(terms.expected_split_date)
    assert isinstance(terms.signal_id, int)

    # And the capture path should use it without an explicit flag.
    _record(str(db), _outcome(split_ratio=None))
    trade = RsaService(str(db)).trade(1)
    assert trade is not None
    assert trade.split_ratio == "1:150"
    assert str(trade.expected_split_date).endswith("-09-02")
    assert trade.signal_id == terms.signal_id


def test_ratio_falls_back_to_a_calendar_signal(tmp_path):
    # KAPA was bought straight off a calendar scan with no buy_signal, so
    # buy_signals-only resolution silently found nothing (2026-08-28).
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "KAPA", "1:7", "2026-09-01")
    terms = _terms(db, "kapa")
    assert terms is not None
    assert (terms.ratio, terms.expected_split_date) == ("1:7", "2026-09-01")
    # rsa_trades.signal_id references buy_signals; a calendar id must not leak in.
    assert terms.signal_id is None


def test_a_pending_buy_signal_wins_over_a_calendar_signal(tmp_path):
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "KAPA", "1:7", "2026-09-01")
    _seed_buy(db, "KAPA", "09/01", "1:8", "k-kapa")
    terms = _terms(db, "KAPA")
    assert terms is not None
    assert terms.ratio == "1:8"
    assert isinstance(terms.signal_id, int)


def test_a_ratio_less_buy_signal_falls_through_to_the_calendar(tmp_path):
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "KAPA", "1:7", "2026-09-01")
    _seed_buy(db, "KAPA", "09/01", None, "k-kapa")
    terms = _terms(db, "KAPA")
    assert terms is not None
    assert (terms.ratio, terms.signal_id) == ("1:7", None)


def test_dismissed_calendar_signals_are_ignored(tmp_path):
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "ZZZZ", "1:9", "2026-09-01")
    store = AutomationRecapStore(str(db))
    store.conn.execute("UPDATE calendar_signals SET status='dismissed'")
    store.conn.commit()
    store.close()
    assert _terms(db, "ZZZZ") is None
