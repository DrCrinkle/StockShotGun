"""Recap ingest — parse_chat_recap extracts all four signal tiers,
and the router's recap_ingest tool persists them to the automation store.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from rsa_domain.recap import (
    AutomationRecapStore,
    parse_chat_recap,
)
from harness import make_core, rows, rsa_router


SAMPLE_RECAP = """ -Stocks Back and Latest-
CUPR - Going CIL

 -UPCOMING BUYS-
-05/27-
RPGL - 1:40 - Went CIL last time

-05/29-
ZOOZ - 1:20

-06/22-
MNDR - 1:6

 -CHATTER-

-RESEARCH POSTED-
-05/27-
BIS - CIL

-05/28-
SLXN - CIL

-05/29-
SCYX - CIL

-06/03-
ATHE - ADR - CIL

 -TBA-
AERT - round down
AREB - 1:250
ASNS - 1:25
DD - CIL
ENZN - OTC - 1:100 merger
GGR - CIL
IPSC - ratio and date TBA
PSNT - CIL
SDIG - merger CIL
SLGD - OTC - merger-R/S, delayed, CIL
SNYR - 1:40
WETO - 1:10 - delayed

 -NOTICES-
*Please remember to post in individual threads*
"""


def test_parse_chat_recap_returns_all_four_tiers():
    result = parse_chat_recap(SAMPLE_RECAP)
    assert len(result.upcoming) == 3
    assert len(result.stock_back) == 1
    assert len(result.research) == 4
    assert len(result.tba) == 12


@pytest.mark.parametrize("header,stored", [("9/3", "09/03"), ("09/03", "09/03"), ("9/31", "9/31"), ("2026-09-03", "2026-09-03")])
def test_date_header_never_drops_the_buys_under_it(header, stored):
    """A date that cannot be read is kept as written: the buy is listed and is
    never due. Read as a section name, it hid every buy below it."""
    (buy,) = parse_chat_recap(f"-UPCOMING BUYS-\n-{header}-\nZOOZ - 1:20\n").upcoming
    assert (buy.ticker, buy.date_mmdd) == ("ZOOZ", stored)


def test_research_signals_carry_date_and_notes():
    result = parse_chat_recap(SAMPLE_RECAP)
    by_ticker = {r.ticker: r for r in result.research}
    assert by_ticker["BIS"].date_mmdd == "05/27"
    assert by_ticker["BIS"].notes == "CIL"
    assert by_ticker["ATHE"].date_mmdd == "06/03"
    assert "ADR" in by_ticker["ATHE"].notes
    assert "CIL" in by_ticker["ATHE"].notes


def test_tba_extracts_embedded_ratios():
    """TBA entries like 'ENZN - OTC - 1:100 merger' carry the ratio embedded
    in the notes column — the parser must surface it as `ratio` regardless."""
    result = parse_chat_recap(SAMPLE_RECAP)
    by_ticker = {t.ticker: t for t in result.tba}
    assert by_ticker["AREB"].ratio == "1:250"
    assert by_ticker["ENZN"].ratio == "1:100"  # embedded in middle of notes
    assert "OTC" in by_ticker["ENZN"].notes
    assert "merger" in by_ticker["ENZN"].notes
    assert by_ticker["WETO"].ratio == "1:10"
    assert "delayed" in by_ticker["WETO"].notes
    # Entries with no ratio at all
    assert by_ticker["AERT"].ratio is None
    assert by_ticker["AERT"].notes == "round down"
    assert by_ticker["DD"].ratio is None
    assert by_ticker["DD"].notes == "CIL"


def test_chatter_and_notices_sections_produce_no_signals():
    """Empty CHATTER and meta NOTICES contribute zero signals."""
    result = parse_chat_recap(SAMPLE_RECAP)
    all_tickers = (
        {u.ticker for u in result.upcoming}
        | {s.ticker for s in result.stock_back}
        | {r.ticker for r in result.research}
        | {t.ticker for t in result.tba}
    )
    # The * line in NOTICES contains no ticker — should not leak through
    assert "Please" not in {t.upper() for t in all_tickers}
    assert "*" not in {t for t in all_tickers}


def test_record_recap_persists_research_and_tba(tmp_path: Path):
    db = tmp_path / "automation.sqlite3"
    store = AutomationRecapStore(str(db))
    result = parse_chat_recap(SAMPLE_RECAP)
    counts = store.record_recap(SAMPLE_RECAP, result, datetime.now())
    store.close()
    assert counts["new_research"] == 4
    assert counts["new_tba"] == 12

    research_rows = rows(db, "SELECT ticker FROM research_signals WHERE status = 'active'")
    assert {r["ticker"] for r in research_rows} == {"BIS", "SLXN", "SCYX", "ATHE"}

    tba_rows = rows(db, "SELECT ticker FROM tba_candidates WHERE status = 'active'")
    assert {t["ticker"] for t in tba_rows} == {
        "AERT", "AREB", "ASNS", "DD", "ENZN", "GGR",
        "IPSC", "PSNT", "SDIG", "SLGD", "SNYR", "WETO",
    }


def test_record_recap_deduplicates_on_replay(tmp_path: Path):
    """Re-ingesting the same recap must not double-insert signals."""
    store = AutomationRecapStore(str(tmp_path / "automation.sqlite3"))
    result = parse_chat_recap(SAMPLE_RECAP)
    first = store.record_recap(SAMPLE_RECAP, result, datetime.now())
    second = store.record_recap(SAMPLE_RECAP, result, datetime.now())
    assert first == {
        "new_buy_signals": 3,
        "new_sell_triggers": 1,
        "new_research": 4,
        "new_tba": 12,
    }
    # dedup via each table's UNIQUE key; an unchanged stock-back line is not
    # a new sell trigger
    assert second == {
        "new_buy_signals": 0,
        "new_sell_triggers": 0,
        "new_research": 0,
        "new_tba": 0,
    }
    store.close()


@pytest.fixture
def router(tmp_path: Path) -> ExecutionEngine:
    core = make_core(tmp_path)
    return rsa_router(
        broker_servers={},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        store_path=str(tmp_path / "automation.sqlite3"),
    )


def test_router_recap_ingest_returns_structured_summary(router: ExecutionEngine):
    out = asyncio.run(router.recap_ingest(SAMPLE_RECAP))
    assert out["ok"]
    assert out["counts"]["new_research"] == 4
    assert out["counts"]["new_tba"] == 12
    assert len(out["upcoming"]) == 3
    assert len(out["research"]) == 4
    assert len(out["tba"]) == 12
    # Spot-check one TBA entry preserves the embedded ratio
    enzn = next(t for t in out["tba"] if t["ticker"] == "ENZN")
    assert enzn["ratio"] == "1:100"
