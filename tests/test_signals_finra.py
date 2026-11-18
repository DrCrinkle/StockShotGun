from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

import httpx
import pytest

import rsa_domain.signals.finra as finra
from rsa_domain.signals.finra import parse_daily_list_payload

# Real Daily List rows recorded 2026-10-02 (window 2026-09-01..2026-10-02):
# every reverse split in the window, two forward splits, four other actions.
FIXTURE = Path(__file__).parent / "fixtures" / "finra_daily_list_sample.json"

# Captured at import, before tests/conftest.py's autouse fixture swaps in the
# network blocker, so the fetch tests below can exercise the real function.
_REAL_FETCH = finra.fetch_daily_list


def load_fixture() -> list[dict]:
    return json.loads(FIXTURE.read_text())


def test_parse_keeps_only_reverse_splits():
    signals = parse_daily_list_payload(load_fixture())
    assert len(signals) == 26
    for s in signals:
        num, den = s.ratio.split(":")
        assert int(num) < int(den), f"{s.ticker} ratio {s.ratio} is not a reverse split"


def test_golden_signal_from_fixture():
    by_ticker = {s.ticker: s for s in parse_daily_list_payload(load_fixture())}
    buru = by_ticker["BURU"]
    assert buru.ratio == "1:40"
    assert buru.effective_date == "2026-09-02"
    assert buru.company == "Nuburu, Inc. Common Stock"
    # the temporary post-split symbol survives in raw for the sweep
    assert buru.raw["newSymbolCode"] == "BURUD"


def test_decimal_ratio_is_reduced_to_integers():
    by_ticker = {s.ticker: s for s in parse_daily_list_payload(load_fixture())}
    assert by_ticker["VRHI"].ratio == "2:5"  # FINRA "1:2.5"


@pytest.mark.parametrize(
    "row",
    [
        {"oldSymbolCode": "AAAA", "reverseSplitRate": None, "exDate": "2026-09-02 00:00:00.0"},
        {"oldSymbolCode": "AAAA", "reverseSplitRate": "1:1", "exDate": "2026-09-02 00:00:00.0"},
        {"oldSymbolCode": "AAAA", "reverseSplitRate": "3:1", "exDate": "2026-09-02 00:00:00.0"},
        {"oldSymbolCode": "AAAA", "reverseSplitRate": "0:10", "exDate": "2026-09-02 00:00:00.0"},
        {"oldSymbolCode": "AAAA", "reverseSplitRate": "garbage", "exDate": "2026-09-02 00:00:00.0"},
        {"oldSymbolCode": "", "reverseSplitRate": "1:10", "exDate": "2026-09-02 00:00:00.0"},
        {"reverseSplitRate": "1:10"},
        "not a dict",
    ],
)
def test_malformed_or_non_reverse_rows_are_skipped(row):
    assert parse_daily_list_payload([row]) == []


def test_unparseable_ex_date_is_none():
    [s] = parse_daily_list_payload(
        [{"oldSymbolCode": "abcd", "reverseSplitRate": "1:10", "exDate": "soon"}]
    )
    assert s.ticker == "ABCD"
    assert s.effective_date is None


def test_non_list_payload_is_empty():
    assert parse_daily_list_payload(None) == []
    assert parse_daily_list_payload({"statusCode": 400}) == []  # type: ignore[arg-type]


@pytest.fixture
def mocked_finra(monkeypatch: pytest.MonkeyPatch):
    """Serve canned pages through httpx.MockTransport and restore the real
    fetch_daily_list. Returns an installer that records each request body."""
    monkeypatch.setattr(finra, "fetch_daily_list", _REAL_FETCH)
    real_client = httpx.AsyncClient

    def install(pages: list) -> list[dict]:
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.append(body)
            index = body["offset"] // body["limit"]
            return httpx.Response(200, json=pages[index] if index < len(pages) else [])

        def client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(finra.httpx, "AsyncClient", client_factory)
        return seen

    return install


def test_fetch_paginates_until_short_page(mocked_finra, monkeypatch):
    monkeypatch.setattr(finra, "PAGE_LIMIT", 2)
    seen = mocked_finra([[{"n": 1}, {"n": 2}], [{"n": 3}]])
    rows = asyncio.run(finra.fetch_daily_list(lookback_days=3, today=date(2026, 10, 2)))
    assert [r["n"] for r in rows] == [1, 2, 3]
    assert [b["offset"] for b in seen] == [0, 2]
    assert seen[0]["dateRangeFilters"] == [
        {
            "fieldName": "dailyListDatetime",
            "startDate": "2026-09-29",
            "endDate": "2026-10-02",
        }
    ]


def test_fetch_stops_at_page_cap(mocked_finra, monkeypatch):
    monkeypatch.setattr(finra, "PAGE_LIMIT", 1)
    monkeypatch.setattr(finra, "MAX_PAGES", 3)
    mocked_finra([[{"n": i}] for i in range(10)])
    with pytest.raises(RuntimeError, match="exceeded 3 pages"):
        asyncio.run(finra.fetch_daily_list(today=date(2026, 10, 2)))


def test_fetch_rejects_error_envelope(mocked_finra):
    mocked_finra([{"statusCode": 400}])
    with pytest.raises(ValueError, match="unexpected FINRA payload"):
        asyncio.run(finra.fetch_daily_list(today=date(2026, 10, 2)))
