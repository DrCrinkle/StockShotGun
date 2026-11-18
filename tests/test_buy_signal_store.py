"""One buy signal per set of terms.

A buy signal is the recap's ticker, date, ratio and round. Its notes are
free text the recap may edit at any time; an edit updates the signal's notes
and never adds a second signal, which `automate` would buy again. A store
written before this rule keeps the oldest pending signal of each set of terms
and supersedes the rest, carrying what they placed onto it; a pending signal
whose terms already executed is superseded by the executed one.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime

import pytest

from harness import pre_round6_store, rows
from rsa_domain.recap import AutomationRecapStore
from rsa_domain.service import RsaService
from rsa_domain.signals.nasdaq import CalendarSignal

NOW = datetime(2026, 11, 18, 9, 0, 0)
BUYS = "-UPCOMING BUYS-\n-11/18-\n{}\n"


def _signals(db):
    return [
        (r["id"], r["ticker"], r["round_num"], r["notes"], r["status"], r["superseded_by"])
        for r in rows(db, "SELECT * FROM buy_signals ORDER BY id")
    ]


def _ingest(db, *lines):
    return RsaService(db).ingest_recap(BUYS.format("\n".join(lines)), NOW)[1]["new_buy_signals"]


def test_a_notes_edit_updates_the_pending_signal_instead_of_adding_one(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    assert _ingest(db, "KAPA - 1:10 - round 1") == 1
    assert _ingest(db, "KAPA - 1:10 - round 1 - confirmed in 8-K") == 0

    assert _signals(db) == [(1, "KAPA", 1, "confirmed in 8-K", "pending", None)]


def test_a_notes_edit_after_the_buy_executed_adds_nothing(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    _ingest(db, "KAPA - 1:10 - round 1")
    with closing(AutomationRecapStore(db)) as store:
        store.mark_buy_signals_executed([1], NOW)
    assert _ingest(db, "KAPA - 1:10 - round 1 - confirmed in 8-K") == 0
    assert _ingest(db, "KAPA - 1:10 - round 1") == 0

    assert _signals(db) == [(1, "KAPA", 1, "", "executed", None)]


def test_a_different_round_date_or_ratio_is_a_new_signal(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    _ingest(db, "KAPA - 1:10 - round 1")
    assert _ingest(db, "KAPA - 1:10 - round 2") == 1
    assert _ingest(db, "KAPA - 1:20 - round 1") == 1
    service = RsaService(db)
    _, counts = service.ingest_recap("-UPCOMING BUYS-\n-11/19-\nKAPA - 1:10 - round 1\n", NOW)
    assert counts["new_buy_signals"] == 1

    assert [s[0] for s in _signals(db)] == [1, 2, 3, 4]


def test_a_signal_with_no_date_or_round_is_still_one_signal(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    service = RsaService(db)
    service.ingest_recap("-UPCOMING BUYS-\nABC - 1:5\n", NOW)
    _, counts = service.ingest_recap("-UPCOMING BUYS-\nABC - 1:5 - OTC\n", NOW)

    assert counts["new_buy_signals"] == 0
    assert [(s[0], s[3]) for s in _signals(db)] == [(1, "OTC")]


def _calendar_signal(store, ticker, ratio, effective):
    store.upsert_calendar_signals(
        [CalendarSignal(ticker=ticker, ratio=ratio, effective_date=effective, company="Co",
                        raw={"symbol": ticker})],
        source="nasdaq_calendar",
        now=NOW,
    )
    return store.list_calendar_signals(status="new")[0]["id"]


def test_promoting_a_calendar_signal_whose_buy_is_already_queued_is_refused(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    service = RsaService(db)
    service.ingest_recap("-UPCOMING BUYS-\n-11/20-\nKAPA - 1:10\n", NOW)
    with closing(AutomationRecapStore(db)) as store:
        calendar_id = _calendar_signal(store, "KAPA", "1:10", "2026-11-20")

    with pytest.raises(ValueError, match="#1"):
        service.promote_signal(calendar_id, NOW)
    assert [s[0] for s in _signals(db)] == [1]
    assert [r["status"] for r in rows(db, "SELECT status FROM calendar_signals")] == ["new"]


# --- a store from before this rule -------------------------------------------

OLD_BUYS = [
    ("KAPA", "11/18", "1:10", 1, "", "pending"),  # 1: keeps; 2 duplicates it
    ("KAPA", "11/18", "1:10", 1, "confirmed", "pending"),  # 2
    ("ABC", None, "1:5", None, "", "pending"),  # 3: keeps; 4 duplicates it (no date, no round)
    ("ABC", None, "1:5", None, "OTC", "pending"),  # 4
    ("XYZ", "11/17", "1:4", 1, "", "executed"),  # 5: already bought
    ("XYZ", "11/17", "1:4", 1, "edited", "pending"),  # 6: would buy XYZ again
    ("QQQ", "11/16", "1:8", 1, "", "executed"),  # 7, 8: the double buy, already done
    ("QQQ", "11/16", "1:8", 1, "edited", "executed"),
    ("KAPA", "11/18", "1:10", 2, "", "pending"),  # 9: another round
]
OLD_TARGETS = (
    (1, "Robinhood", "", "owed"),
    (1, "Robinhood", "R1", "placed"),
    (2, "Robinhood", "", "owed"),
    (2, "Robinhood", "R1", "failed"),  # 1 placed there: placed wins
    (2, "Robinhood", "R2", "failed"),  # owed: the keeper must still buy in R2
    (2, "Public", "", "done"),  # 2 bought at Public: the keeper must not again
    (6, "Public", "", "done"),
)


def _targets(db, source_id):
    return {
        (r["broker"], r["account_id"]): r["state"]
        for r in rows(
            db,
            "SELECT broker, account_id, state FROM automation_targets"
            " WHERE kind = 'buy' AND source_id = ?",
            source_id,
        )
    }


def test_an_existing_store_keeps_one_pending_signal_per_set_of_terms(tmp_path):
    db = str(tmp_path / "old.sqlite3")
    pre_round6_store(db, OLD_BUYS, OLD_TARGETS)

    due = [b.id for b in RsaService(db).due_buys(NOW.date())]
    assert due == [1, 3, 9]
    assert [(s[0], s[4], s[5]) for s in _signals(db)] == [
        (1, "pending", None),
        (2, "superseded", 1),
        (3, "pending", None),
        (4, "superseded", 3),
        (5, "executed", None),
        (6, "superseded", 5),
        (7, "executed", None),
        (8, "executed", None),
        (9, "pending", None),
    ]
    assert _targets(db, 1) == {
        ("Robinhood", ""): "owed",
        ("Robinhood", "R1"): "placed",
        ("Robinhood", "R2"): "failed",
        ("Public", ""): "done",
    }
    assert _targets(db, 5) == {}  # an executed keeper is left as it was

    before = _signals(db)
    assert [b.id for b in RsaService(db).due_buys(NOW.date())] == due  # reopening changes nothing
    assert _signals(db) == before


def test_a_migrated_store_buys_a_replayed_line_once(tmp_path):
    db = str(tmp_path / "old.sqlite3")
    pre_round6_store(db, OLD_BUYS, OLD_TARGETS)
    service = RsaService(db)
    _, counts = service.ingest_recap(
        "-UPCOMING BUYS-\n-11/16-\nQQQ - 1:8 - round 1\n-11/17-\nXYZ - 1:4 - round 1\n"
        "-11/18-\nKAPA - 1:10 - round 1 - confirmed\n",
        NOW,
    )

    assert counts["new_buy_signals"] == 0
    assert [b.id for b in service.due_buys(NOW.date())] == [1, 3, 9]


def test_the_store_holds_one_pending_signal_per_set_of_terms(tmp_path):
    import sqlite3

    db = str(tmp_path / "s.sqlite3")
    _ingest(db, "KAPA - 1:10 - round 1")
    conn = sqlite3.connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes, signal_key,"
            " status, created_at) VALUES ('KAPA', '11/18', '1:10', 1, 'x', 'other', 'pending', '')"
        )
    conn.close()
