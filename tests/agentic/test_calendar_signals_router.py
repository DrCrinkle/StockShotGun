"""Calendar-signal router tools: scan_signals, dismiss_signal, promote_signal.

scan_signals ingests the Nasdaq reverse-split calendar (or an injected
fetcher, for tests) into `calendar_signals`; dismiss_signal / promote_signal
act on staged 'new' rows. Read/ingest + staging only — no order ever gets
placed from these tools directly.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from rsa_domain.recap import AutomationRecapStore  # type: ignore[import-untyped]
from enforcement import AuditLog, EnforcementCore, ProposalStore
from enforcement.circuit_breaker import CircuitBreaker
from rsa_domain.service import SignalSource  # type: ignore[import-untyped]
from rsa_domain.signals.nasdaq import CalendarSignal


@pytest.fixture
def engine(tmp_path: Path) -> ExecutionEngine:
    core = EnforcementCore(
        proposal_store=ProposalStore(tmp_path / "proposals.sqlite"),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        breaker=CircuitBreaker(threshold=3, cooldown_seconds=10.0),
        proposal_ttl_seconds=60.0,
    )
    return ExecutionEngine(
        broker_servers={},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        store_path=str(tmp_path / "automation.sqlite3"),
    )


def _seed_signal(db_path: str) -> int:
    store = AutomationRecapStore(db_path)
    store.upsert_calendar_signals(
        [
            CalendarSignal(
                ticker="ABCD",
                ratio="1:25",
                effective_date="2099-01-15",
                company="",
                raw={},
            )
        ],
        source="nasdaq_calendar",
        now=datetime(2026, 7, 1),
    )
    row_id = store.list_calendar_signals()[0]["id"]
    store.conn.close()
    return row_id


def test_scan_signals_refresh_false_reads_store(engine: ExecutionEngine):
    _seed_signal(engine.store_path)
    result = asyncio.run(engine.scan_signals(refresh=False))
    assert result["ok"] is True
    assert result["signals"][0]["ticker"] == "ABCD"
    assert result["counts"] == {"new": 0, "seen": 0, "expired": 0}


def test_scan_signals_refresh_true_uses_injected_fetcher(
    engine: ExecutionEngine, monkeypatch: pytest.MonkeyPatch
):
    async def _real_fetcher_should_never_be_called(*args, **kwargs):
        raise AssertionError("real fetcher called")

    monkeypatch.setattr(
        "rsa_domain.signals.nasdaq.fetch_splits_calendar", _real_fetcher_should_never_be_called
    )

    async def fake_fetch():
        return [
            CalendarSignal(
                ticker="ZZZZ",
                ratio="1:8",
                effective_date="2099-02-01",
                company="",
                raw={},
            )
        ]

    engine.signal_sources = [SignalSource("nasdaq_calendar", fake_fetch)]
    result = asyncio.run(engine.scan_signals(refresh=True))
    assert result["counts"]["new"] == 1
    assert result["signals"][0]["ticker"] == "ZZZZ"


def test_scan_signals_refresh_true_fetch_failure_returns_structured_error(
    engine: ExecutionEngine,
):
    async def failing_fetch():
        raise RuntimeError("nasdaq down")

    engine.signal_sources = [SignalSource("nasdaq_calendar", failing_fetch)]
    result = asyncio.run(engine.scan_signals(refresh=True))
    assert result["ok"] is False
    assert "nasdaq down" in result["error"]


def test_dismiss_signal(engine: ExecutionEngine):
    row_id = _seed_signal(engine.store_path)
    result = asyncio.run(engine.dismiss_signal(signal_id=row_id, reason="illiquid"))
    assert result["ok"] is True
    store = AutomationRecapStore(engine.store_path)
    assert store.list_calendar_signals()[0]["status"] == "dismissed"
    store.conn.close()


def test_dismiss_unknown_signal_errors_cleanly(engine: ExecutionEngine):
    result = asyncio.run(engine.dismiss_signal(signal_id=99999, reason="whatever"))
    assert result["ok"] is False
    assert "not found" in result["error"]


def test_promote_signal_creates_buy_signal(engine: ExecutionEngine):
    row_id = _seed_signal(engine.store_path)
    result = asyncio.run(engine.promote_signal(signal_id=row_id))
    assert result["ok"] is True
    assert isinstance(result["buy_signal_id"], int)


def test_promote_unknown_signal_errors_cleanly(engine: ExecutionEngine):
    result = asyncio.run(engine.promote_signal(signal_id=99999))
    assert result["ok"] is False
    assert "not found" in result["error"]


def test_calendar_signal_tools_registered_as_fastmcp_tools(engine: ExecutionEngine):
    from agentic.router._server import build_router_fastmcp_server

    app = build_router_fastmcp_server(engine)
    tools = asyncio.run(app.list_tools())
    names = {t.name for t in tools}
    assert {"scan_signals", "dismiss_signal", "promote_signal"} <= names


def _fake(signals=None, error=None):
    async def fetch():
        if error:
            raise RuntimeError(error)
        return signals or []

    return fetch


def _cs(ticker, ratio="1:10", effective_date="2099-02-01"):
    return CalendarSignal(
        ticker=ticker, ratio=ratio, effective_date=effective_date, company="", raw={}
    )


def test_scan_signals_ingests_both_sources(engine: ExecutionEngine):
    engine.signal_sources = [
        SignalSource("nasdaq_calendar", _fake([_cs("NASQ")])),
        SignalSource("finra_otc_daily_list", _fake([_cs("OTCX", ratio="2:5")])),
    ]
    result = asyncio.run(engine.scan_signals(refresh=True))
    assert result["ok"] is True
    assert result["counts"]["new"] == 2
    assert "errors" not in result
    by_ticker = {row["ticker"]: row for row in result["signals"]}
    assert by_ticker["NASQ"]["source"] == "nasdaq_calendar"
    assert by_ticker["OTCX"]["source"] == "finra_otc_daily_list"


def test_scan_signals_one_source_down_still_ingests_the_other(engine: ExecutionEngine):
    engine.signal_sources = [
        SignalSource("nasdaq_calendar", _fake(error="nasdaq down")),
        SignalSource("finra_otc_daily_list", _fake([_cs("OTCX")])),
    ]
    result = asyncio.run(engine.scan_signals(refresh=True))
    assert result["ok"] is True
    assert result["errors"] == {"nasdaq_calendar": "nasdaq down"}
    assert [row["ticker"] for row in result["signals"]] == ["OTCX"]


def test_scan_signals_all_sources_down_is_structured_error(engine: ExecutionEngine):
    engine.signal_sources = [
        SignalSource("nasdaq_calendar", _fake(error="nasdaq down")),
        SignalSource("finra_otc_daily_list", _fake(error="finra down")),
    ]
    result = asyncio.run(engine.scan_signals(refresh=True))
    assert result["ok"] is False
    assert set(result["errors"]) == {"nasdaq_calendar", "finra_otc_daily_list"}
    assert "finra down" in result["error"]


def _filing(accession="0001213900-26-105209", ticker="ITOC"):
    from rsa_domain.signals.edgar import SplitFiling

    return SplitFiling(
        accession=accession,
        cik="0001970544",
        company="iTonic Holdings Ltd",
        tickers=(ticker,) if ticker else (),
        form="6-K",
        file_date="2026-09-30",
        items=(),
        url="https://www.sec.gov/Archives/edgar/data/1970544/000121390026105209/x.htm",
        raw={"adsh": accession},
    )


def test_scan_split_filings_stores_and_returns_leads(engine: ExecutionEngine):
    async def fetch(lookback_days):
        assert lookback_days == 3
        return [_filing(), _filing("0001213900-26-093732")]

    engine.edgar_fetcher = fetch
    result = asyncio.run(engine.scan_split_filings())
    assert result["ok"] is True
    assert result["counts"] == {"new": 2, "seen": 0}
    assert {lead["ticker"] for lead in result["leads"]} == {"ITOC"}
    assert all(lead["calendar_signal_count"] == 0 for lead in result["leads"])
    assert "raw_json" not in result["leads"][0]

    again = asyncio.run(engine.scan_split_filings())
    assert again["counts"] == {"new": 0, "seen": 2}


def test_scan_split_filings_failure_is_structured(engine: ExecutionEngine):
    async def fetch(lookback_days):
        raise RuntimeError("SEC_USER_AGENT is not set")

    engine.edgar_fetcher = fetch
    result = asyncio.run(engine.scan_split_filings())
    assert result == {
        "ok": False,
        "error": "SEC_USER_AGENT is not set",
        "source": "edgar_fts",
    }


def test_dismiss_edgar_lead(engine: ExecutionEngine):
    async def fetch(lookback_days):
        return [_filing()]

    engine.edgar_fetcher = fetch
    lead_id = asyncio.run(engine.scan_split_filings())["leads"][0]["id"]
    result = asyncio.run(engine.dismiss_edgar_lead(lead_id=lead_id, reason="cash in lieu"))
    assert result == {"ok": True, "lead_id": lead_id, "status": "dismissed"}
    assert asyncio.run(engine.scan_split_filings())["leads"] == []
    again = asyncio.run(engine.dismiss_edgar_lead(lead_id=lead_id, reason="x"))
    assert again["ok"] is False


def test_find_split_filings(engine: ExecutionEngine, monkeypatch: pytest.MonkeyPatch):
    from rsa_domain.signals import edgar

    async def resolve(ticker):
        return "0001970544" if ticker == "ITOC" else None

    async def fetch(lookback_days=365, today=None, cik=None):
        assert cik == "0001970544"
        return [_filing()]

    monkeypatch.setattr(edgar, "resolve_cik", resolve)
    monkeypatch.setattr(edgar, "fetch_split_filings", fetch)
    result = asyncio.run(engine.find_split_filings(ticker="ITOC"))
    assert result["ok"] is True
    assert result["cik"] == "0001970544"
    assert result["filings"][0]["form"] == "6-K"
    assert result["filings"][0]["url"].endswith("/x.htm")

    unknown = asyncio.run(engine.find_split_filings(ticker="NOPE"))
    assert unknown["ok"] is True and unknown["cik"] is None and unknown["filings"] == []


def test_find_split_filings_failure_is_structured(engine: ExecutionEngine):
    # the autouse conftest guard makes the real lookup raise
    result = asyncio.run(engine.find_split_filings(ticker="ITOC"))
    assert result["ok"] is False
    assert "disabled in tests" in result["error"]
