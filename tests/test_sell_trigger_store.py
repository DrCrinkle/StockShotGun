"""At most one pending sell trigger per ticker.

A stock-back line that changes in a later recap supersedes the ticker's
pending trigger (kept as 'superseded', pointing at its successor) instead of
adding a second one; `automate` sized each pending trigger to the full
holdings, so two pending triggers sold one position twice. A store written
before this rule is collapsed to its newest pending trigger per ticker.
"""

from __future__ import annotations

from datetime import datetime

from harness import pre_round5_store, rows
from rsa_domain.service import RsaService

STOCK_BACK = "-STOCKS BACK AND LATEST-\nKAPA - {}\n"


def _triggers(db):
    return [
        (r["id"], r["status"], r["superseded_by"])
        for r in rows(db, "SELECT id, status, superseded_by FROM pending_sell_triggers ORDER BY id")
    ]


def test_a_changed_stock_back_line_supersedes_the_pending_trigger(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    service = RsaService(db)
    service.ingest_recap(STOCK_BACK.format("Public"), datetime.now())
    _, counts = service.ingest_recap(STOCK_BACK.format("Public, Fennel"), datetime.now())

    assert counts["new_sell_triggers"] == 1
    assert _triggers(db) == [(1, "superseded", 2), (2, "pending", None)]
    assert [(p.id, p.brokers) for p in service.pending_sells()] == [(2, ["Public", "Fennel"])]


def test_a_stock_back_line_that_flips_back_keeps_one_pending_trigger(tmp_path):
    # The fourth line repeats the second's detail, whose trigger exists:
    # nothing is added, so nothing may be superseded either.
    db = str(tmp_path / "s.sqlite3")
    service = RsaService(db)
    for detail in ("Public", "Fennel", "Public", "Fennel"):
        service.ingest_recap(STOCK_BACK.format(detail), datetime.now())

    assert [p.id for p in service.pending_sells()] == [3]


def test_an_existing_store_keeps_only_the_newest_pending_trigger_per_ticker(tmp_path):
    db = str(tmp_path / "old.sqlite3")
    pre_round5_store(
        db,
        [("KAPA", "h1", "pending"), ("KAPA", "h2", "pending"), ("ABC", "h3", "pending"),
         ("KAPA", "h4", "executed")],
    )

    assert [(p.id, p.ticker) for p in RsaService(db).pending_sells()] == [(2, "KAPA"), (3, "ABC")]
    assert [p.id for p in RsaService(db).pending_sells()] == [2, 3]  # reopening changes nothing
    assert _triggers(db) == [
        (1, "superseded", 2),
        (2, "pending", None),
        (3, "pending", None),
        (4, "executed", None),
    ]
