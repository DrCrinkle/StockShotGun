"""RSA ledger capture on the CLI buy paths.

record_rsa_trade existed on the engine but only the MCP router called it, so
every CLI/TUI buy left rsa_trades empty and run_sweep / sell_arrived could not
see the play. `status` reported "No RSA trades on record" after a day of real
fills (2026-08-28).
"""

import asyncio
from datetime import date, datetime


from cli.common import capture_rsa_trade
from rsa_domain.recap import AutomationRecapStore
from rsa_domain.service import RsaService


def _run(coro):
    return asyncio.run(coro)


def _execution(ok=True, dry_run=False, legs=None):
    if legs is None:
        legs = [
            {"broker": "Fennel", "account_id": "acc1", "ok": ok},
            {"broker": "Public", "account_id": "primary", "ok": ok},
        ]
    return {"ticker": "ARTL", "qty": 1.0, "dry_run": dry_run, "results": legs}


class FakeEngine:
    """Records what record_rsa_trade was called with."""

    def __init__(self, result=None, raises=None, store_path=""):
        self.calls = []
        self.store_path = store_path
        self._result = result or {"ok": True, "trade_id": 7, "position_count": 2}
        self._raises = raises

    async def record_rsa_trade(self, **kwargs):
        self.calls.append(kwargs)
        if self._raises:
            raise self._raises
        return self._result


def _capture(engine, action="buy", execution=None, split_ratio="1:100"):
    messages = []
    out = _run(
        capture_rsa_trade(
            engine,
            action=action,
            ticker="ARTL",
            execution=execution if execution is not None else _execution(),
            split_ratio=split_ratio,
            respond=messages.append,
        )
    )
    return out, messages


def test_successful_buy_writes_the_ledger():
    engine = FakeEngine()
    out, messages = _capture(engine)
    assert out["ok"] is True
    assert len(engine.calls) == 1
    assert engine.calls[0]["ticker"] == "ARTL"
    assert engine.calls[0]["split_ratio"] == "1:100"
    assert any("trade #7" in m for m in messages)


def test_sell_never_touches_the_ledger():
    engine = FakeEngine()
    out, messages = _capture(engine, action="sell")
    assert out is None
    assert engine.calls == []
    assert messages == []


def test_dry_run_is_not_recorded():
    # A rehearsal bought nothing; recording it would fabricate a trade.
    engine = FakeEngine()
    out, _ = _capture(engine, execution=_execution(dry_run=True))
    assert out is None
    assert engine.calls == []


def test_all_legs_failed_is_not_recorded():
    engine = FakeEngine()
    out, _ = _capture(engine, execution=_execution(ok=False))
    assert out is None
    assert engine.calls == []


def test_rejected_execution_is_not_recorded():
    engine = FakeEngine()
    execution = _execution()
    execution["rejected"] = True
    out, _ = _capture(engine, execution=execution)
    assert out is None
    assert engine.calls == []


def test_missing_split_ratio_warns_loudly_and_records_nothing():
    # The failure mode this whole fix exists to prevent must never be silent.
    engine = FakeEngine()
    out, messages = _capture(engine, split_ratio=None)
    assert out is None
    assert engine.calls == []
    assert messages, "a skipped ledger write must tell the operator"
    joined = " ".join(messages)
    assert "NOT recorded" in joined
    assert "--split-ratio" in joined


def test_ledger_failure_does_not_hide_that_the_order_was_placed():
    engine = FakeEngine(raises=RuntimeError("db locked"))
    out, messages = _capture(engine)
    assert out is None
    assert any("placed but RSA ledger write failed" in m for m in messages)


def test_engine_refusal_is_surfaced():
    # The engine refuses with an `error` message (record_rsa_trade's shape).
    engine = FakeEngine(result={"ok": False, "error": "duplicate: open trade #3"})
    out, messages = _capture(engine)
    assert out["ok"] is False
    assert any("duplicate: open trade #3" in m for m in messages)


def test_an_unreadable_signal_store_is_reported_not_raised(tmp_path):
    # The order is already placed: a store that cannot be opened must say so
    # through respond, never raise, and never pass for "no split ratio".
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    engine = FakeEngine(store_path=str(blocker / "automation.sqlite3"))
    out, messages = _capture(engine, split_ratio=None)
    assert out is None
    assert engine.calls == []
    assert any("placed but RSA ledger write failed" in m for m in messages)
    assert not any("no split ratio" in m for m in messages)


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
    engine = FakeEngine(store_path=str(db))
    out, _ = _capture(engine, split_ratio=None)
    assert out["ok"] is True
    assert engine.calls[0]["split_ratio"] == "1:150"
    assert str(engine.calls[0]["expected_split_date"]).endswith("-09-02")
    assert engine.calls[0]["signal_id"] == terms.signal_id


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
