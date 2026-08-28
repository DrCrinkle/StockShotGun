"""RSA ledger capture on the CLI buy paths.

record_rsa_trade existed on the engine but only the MCP router called it, so
every CLI/TUI buy left rsa_trades empty and run_sweep / sell_arrived could not
see the play. `status` reported "No RSA trades on record" after a day of real
fills (2026-08-28).
"""

import asyncio
from datetime import datetime

import pytest

from cli.common import capture_rsa_trade, resolve_split_ratio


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
        self.automation_store_path = store_path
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


def test_engine_refusal_reason_is_surfaced():
    engine = FakeEngine(result={"ok": False, "reason": "duplicate_open_trade"})
    out, messages = _capture(engine)
    assert out["ok"] is False
    assert any("duplicate_open_trade" in m for m in messages)


def test_split_ratio_resolves_from_a_pending_buy_signal(tmp_path):
    from automation_recap import AutomationRecapStore

    db = tmp_path / "automation.sqlite3"
    store = AutomationRecapStore(str(db))
    store.conn.execute(
        "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
        " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("ARTL", "09/02", "1:150", 1, "", "k-artl-1", "pending",
         datetime.now().isoformat()),
    )
    store.conn.commit()
    store.close()

    ratio, target_date, signal_id = resolve_split_ratio("artl", str(db))
    assert ratio == "1:150"
    # MM/DD is normalised to ISO for record_rsa_trade's validator.
    assert target_date is not None and target_date.endswith("-09-02")
    assert isinstance(signal_id, int)

    # And the capture path should use it without an explicit flag.
    engine = FakeEngine(store_path=str(db))
    out, _ = _capture(engine, split_ratio=None)
    assert out["ok"] is True
    assert engine.calls[0]["split_ratio"] == "1:150"
    assert str(engine.calls[0]["expected_split_date"]).endswith("-09-02")


def test_resolve_split_ratio_is_safe_when_there_is_no_store():
    assert resolve_split_ratio("ARTL", "/nonexistent/path.sqlite3") == (None, None, None)


def _seed_calendar(db, ticker, ratio, eff):
    from automation_recap import AutomationRecapStore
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


def test_ratio_falls_back_to_a_calendar_signal(tmp_path):
    # KAPA was bought straight off a calendar scan with no buy_signal, so
    # buy_signals-only resolution silently found nothing (2026-08-28).
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "KAPA", "1:7", "2026-09-01")
    ratio, eff, signal_id = resolve_split_ratio("kapa", str(db))
    assert ratio == "1:7"
    assert eff == "2026-09-01"
    # rsa_trades.signal_id references buy_signals; a calendar id must not leak in.
    assert signal_id is None


def test_a_pending_buy_signal_wins_over_a_calendar_signal(tmp_path):
    from automation_recap import AutomationRecapStore
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "KAPA", "1:7", "2026-09-01")
    store = AutomationRecapStore(str(db))
    store.conn.execute(
        "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
        " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("KAPA", "09/01", "1:8", 1, "", "k-kapa", "pending", datetime.now().isoformat()),
    )
    store.conn.commit()
    store.close()
    ratio, _, signal_id = resolve_split_ratio("KAPA", str(db))
    assert ratio == "1:8"
    assert isinstance(signal_id, int)


def test_dismissed_calendar_signals_are_ignored(tmp_path):
    from automation_recap import AutomationRecapStore
    db = tmp_path / "automation.sqlite3"
    _seed_calendar(db, "ZZZZ", "1:9", "2026-09-01")
    store = AutomationRecapStore(str(db))
    store.conn.execute("UPDATE calendar_signals SET status='dismissed'")
    store.conn.commit()
    store.close()
    assert resolve_split_ratio("ZZZZ", str(db)) == (None, None, None)


# ------------------------------------------------------------------ MM/DD dates
from datetime import date as _date

from cli.common import _iso_split_date


@pytest.mark.parametrize(
    "value,expected",
    [
        ("08/28", "2026-08-28"),
        ("08/31", "2026-08-31"),
        ("12/31", "2026-12-31"),
        ("2026-09-01", "2026-09-01"),  # calendar_signals is already ISO
    ],
)
def test_signal_dates_normalise_to_iso(value, expected):
    # buy_signals.target_date is MM/DD but record_rsa_trade validates ISO and
    # rejects anything else, failing the whole ledger write (2026-08-28).
    assert _iso_split_date(value, _date(2026, 8, 28)) == expected


def test_a_stale_month_rolls_to_next_year():
    # January resolved in August means next January, not eight months ago.
    assert _iso_split_date("01/05", _date(2026, 8, 28)) == "2027-01-05"


@pytest.mark.parametrize("value", [None, "", "garbage", "13/40", "2/30/2026"])
def test_unparseable_dates_return_none_rather_than_raising(value):
    # expected_split_date is optional; a bad date must not lose the trade.
    assert _iso_split_date(value, _date(2026, 8, 28)) is None


def test_normalised_date_survives_the_full_resolution_path(tmp_path):
    from automation_recap import AutomationRecapStore

    db = tmp_path / "automation.sqlite3"
    store = AutomationRecapStore(str(db))
    store.conn.execute(
        "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
        " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("OMH", "08/28", "1:50", None, "", "k-omh", "pending",
         datetime.now().isoformat()),
    )
    store.conn.commit()
    store.close()

    _ratio, target_date, _sid = resolve_split_ratio("OMH", str(db))
    assert target_date is not None
    _date.fromisoformat(target_date)  # must not raise — record_rsa_trade requires ISO
