from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

import rsa_domain.signals.edgar as edgar
from rsa_domain.recap import AutomationRecapStore
from rsa_domain.signals.edgar import parse_company_tickers, parse_search_payload

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 10, 2, 12, 0, 0)

# Captured at import, before tests/conftest.py's autouse fixture swaps in the
# network blockers, so the fetch tests below can exercise the real functions.
_REAL_FETCH = edgar.fetch_split_filings
_REAL_RESOLVE = edgar.resolve_cik


def _load(name: str):
    return json.loads((FIXTURES / name).read_text())


# --- parsing -----------------------------------------------------------------


def test_one_filing_per_accession():
    # 40 real hits from one week (2026-09-25..10-02); exhibits repeat filings
    payload = _load("edgar_fts_week_sample.json")
    filings = parse_search_payload(payload)
    assert len(filings) == 33
    assert len({f.accession for f in filings}) == 33


def test_golden_itoc_filings():
    filings = parse_search_payload(_load("edgar_fts_itoc_sample.json"))
    by_acc = {f.accession: f for f in filings}
    assert set(by_acc) == {
        "0001213900-26-093732",
        "0001213900-26-098579",
        "0001213900-26-105209",
    }
    first = by_acc["0001213900-26-093732"]
    assert first.ticker == "ITOC"
    assert first.cik == "0001970544"
    assert first.company == "iTonic Holdings Ltd"
    assert first.form == "6-K"
    assert first.file_date == "2026-08-26"
    assert first.url.startswith(
        "https://www.sec.gov/Archives/edgar/data/1970544/000121390026093732/"
    )


@pytest.mark.parametrize(
    "display, company, tickers, cik",
    [
        ("iTonic Holdings Ltd  (ITOC)  (CIK 0001970544)", "iTonic Holdings Ltd", ("ITOC",), "0001970544"),
        ("CDT Equity Inc.  (CDT, CDTTW)  (CIK 0001896212)", "CDT Equity Inc.", ("CDT", "CDTTW"), "0001896212"),
        ("Harrison Global Holdings Inc.  (CIK 0001984014)", "Harrison Global Holdings Inc.", (), "0001984014"),
    ],
)
def test_display_name_shapes(display, company, tickers, cik):
    [f] = parse_search_payload(
        {
            "hits": {
                "hits": [
                    {
                        "_id": "0000000000-26-000001:doc.htm",
                        "_source": {
                            "adsh": "0000000000-26-000001",
                            "display_names": [display],
                            "form": "8-K",
                            "file_date": "2026-10-01",
                            "items": ["5.03"],
                        },
                    }
                ]
            }
        }
    )
    assert (f.company, f.tickers, f.cik) == (company, tickers, cik)
    assert f.ticker == (tickers[0] if tickers else None)
    assert f.items == ("5.03",)


@pytest.mark.parametrize(
    "hit",
    [
        "not a dict",
        {"_id": "x:y.htm"},
        {"_id": "x:y.htm", "_source": {"display_names": ["A  (CIK 1)"], "form": "8-K", "file_date": "2026-10-01"}},
        {"_id": "x:y.htm", "_source": {"adsh": "x", "display_names": ["garbage"], "form": "8-K", "file_date": "2026-10-01"}},
        {"_id": "x:y.htm", "_source": {"adsh": "x", "display_names": ["A  (CIK 1)"], "file_date": "2026-10-01"}},
    ],
)
def test_malformed_hits_are_skipped(hit):
    assert parse_search_payload({"hits": {"hits": [hit]}}) == []


def test_non_dict_payload_is_empty():
    assert parse_search_payload(None) == []
    assert parse_search_payload({"error": "x"}) == []


def test_company_tickers_map():
    mapping = parse_company_tickers(_load("sec_company_tickers_sample.json"))
    assert mapping["ITOC"] == "0001970544"
    assert mapping["AAPL"] == "0000320193"


# --- fetching ----------------------------------------------------------------


@pytest.fixture
def mocked_sec(monkeypatch: pytest.MonkeyPatch):
    """Serve canned EDGAR responses through httpx.MockTransport and restore
    the real fetch functions. `install(handler)` returns the request log."""
    monkeypatch.setattr(edgar, "fetch_split_filings", _REAL_FETCH)
    monkeypatch.setattr(edgar, "resolve_cik", _REAL_RESOLVE)
    monkeypatch.setattr(edgar, "REQUEST_INTERVAL_S", 0)
    monkeypatch.setattr(edgar, "RETRY_BACKOFF_S", 0)
    monkeypatch.setenv(edgar.USER_AGENT_ENV, "StockShotGun tests test@example.com")
    real_client = httpx.AsyncClient

    def install(handler):
        seen: list[httpx.Request] = []

        def logging_handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        def client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(logging_handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(edgar.httpx, "AsyncClient", client_factory)
        return seen

    return install


def _page(n_hits: int, total: int, start: int = 0) -> dict:
    return {
        "hits": {
            "total": {"value": total},
            "hits": [
                {
                    "_id": f"0000000000-26-{i:06d}:doc.htm",
                    "_source": {
                        "adsh": f"0000000000-26-{i:06d}",
                        "display_names": [f"Co {i}  (T{i})  (CIK {i})"],
                        "form": "8-K",
                        "file_date": "2026-10-01",
                    },
                }
                for i in range(start, start + n_hits)
            ],
        }
    }


def test_fetch_paginates_with_from_and_sends_user_agent(mocked_sec, monkeypatch):
    monkeypatch.setattr(edgar, "PAGE_SIZE", 2)

    def handler(request):
        offset = int(request.url.params["from"])
        return httpx.Response(200, json=_page(min(2, 3 - offset), total=3, start=offset))

    seen = mocked_sec(handler)
    filings = asyncio.run(edgar.fetch_split_filings(lookback_days=3, today=date(2026, 10, 2)))
    assert len(filings) == 3
    assert [r.url.params["from"] for r in seen] == ["0", "2"]
    first = seen[0]
    assert first.headers["User-Agent"] == "StockShotGun tests test@example.com"
    assert first.url.params["startdt"] == "2026-09-29"
    assert first.url.params["enddt"] == "2026-10-02"
    assert "6-K" in first.url.params["forms"].split(",")
    assert "ciks" not in first.url.params


def test_fetch_by_cik_drops_form_filter(mocked_sec):
    seen = mocked_sec(lambda request: httpx.Response(200, json=_page(1, total=1)))
    asyncio.run(edgar.fetch_split_filings(lookback_days=30, cik="1970544"))
    assert seen[0].url.params["ciks"] == "0001970544"
    assert "forms" not in seen[0].url.params


def test_fetch_retries_transient_500(mocked_sec):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500)
        return httpx.Response(200, json=_page(1, total=1))

    mocked_sec(handler)
    filings = asyncio.run(edgar.fetch_split_filings())
    assert len(filings) == 1
    assert calls["n"] == 2


def test_fetch_gives_up_after_retries(mocked_sec):
    mocked_sec(lambda request: httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(edgar.fetch_split_filings())


def test_fetch_does_not_retry_4xx(mocked_sec):
    seen = mocked_sec(lambda request: httpx.Response(403))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(edgar.fetch_split_filings())
    assert len(seen) == 1


def test_missing_user_agent_fails_loudly(mocked_sec, monkeypatch):
    monkeypatch.delenv(edgar.USER_AGENT_ENV)
    mocked_sec(lambda request: httpx.Response(200, json=_page(0, total=0)))
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        asyncio.run(edgar.fetch_split_filings())


def test_resolve_cik(mocked_sec):
    mocked_sec(lambda request: httpx.Response(200, json=_load("sec_company_tickers_sample.json")))
    assert asyncio.run(edgar.resolve_cik("itoc")) == "0001970544"
    assert asyncio.run(edgar.resolve_cik("NOPE")) is None


# --- storage -----------------------------------------------------------------


def test_leads_upsert_is_idempotent_and_never_resurrects(tmp_path):
    store = AutomationRecapStore(str(tmp_path / "a.sqlite3"))
    filings = parse_search_payload(_load("edgar_fts_itoc_sample.json"))
    assert store.upsert_edgar_leads(filings, now=NOW) == {"new": 3, "seen": 0}
    assert store.upsert_edgar_leads(filings, now=NOW) == {"new": 0, "seen": 3}

    lead = store.list_edgar_leads()[0]
    assert lead["ticker"] == "ITOC"
    assert lead["file_date"] == "2026-09-30"  # newest first
    store.dismiss_edgar_lead(lead["id"], reason="cash in lieu", now=NOW)
    store.upsert_edgar_leads(filings, now=NOW)
    assert len(store.list_edgar_leads()) == 2
    assert store.list_edgar_leads(status="dismissed")[0]["dismissed_reason"] == "cash in lieu"
    with pytest.raises(ValueError, match="not 'new'"):
        store.dismiss_edgar_lead(lead["id"], reason="again", now=NOW)
    with pytest.raises(ValueError, match="not found"):
        store.dismiss_edgar_lead(99999, reason="x", now=NOW)
    store.close()


def test_lead_reports_calendar_coverage(tmp_path):
    from rsa_domain.signals.nasdaq import CalendarSignal

    store = AutomationRecapStore(str(tmp_path / "a.sqlite3"))
    filings = parse_search_payload(_load("edgar_fts_itoc_sample.json"))
    store.upsert_edgar_leads(filings, now=NOW)
    assert {row["calendar_signal_count"] for row in store.list_edgar_leads()} == {0}

    store.upsert_calendar_signals(
        [CalendarSignal(ticker="ITOC", ratio="1:16", effective_date="2026-10-05", company="", raw={})],
        source="nasdaq_calendar",
        now=NOW,
    )
    assert {row["calendar_signal_count"] for row in store.list_edgar_leads()} == {1}
    store.close()
