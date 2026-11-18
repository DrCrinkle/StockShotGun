"""FINRA OTC Daily List source adapter.

Pure source layer: fetch + parse only, same contract as `signals.nasdaq`.
Storage lives in `AutomationRecapStore.upsert_calendar_signals`;
orchestration in the `signals` CLI and the router's `scan_signals`.

The Nasdaq calendar misses most OTC names; FINRA's Daily List carries every
OTC corporate action, including reverse splits with ratio and ex-date. FINRA
publishes about one trading day before the ex-date, so this source confirms
OTC splits rather than giving early warning (see
specs/primary-source-signals.md).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import httpx

from rsa_domain.ratio import parse_ratio
from rsa_domain.signals.nasdaq import CalendarSignal

FINRA_DAILY_LIST_URL = (
    "https://api.finra.org/data/group/otcMarket/name/otcDailyList"
)

SOURCE_NAME = "finra_otc_daily_list"

# FINRA's public datasets need no key. Page size is ours to pick; a month of
# Daily List rows is already >1000, so pagination is not optional.
PAGE_LIMIT = 1000
# Hard stop so a pagination bug can't loop forever against FINRA.
MAX_PAGES = 20

def _parse_date(raw_date: Any) -> str | None:
    """FINRA dates look like "2026-09-02 00:00:00.0"; keep the date part."""
    if not isinstance(raw_date, str) or not raw_date.strip():
        return None
    try:
        return datetime.strptime(raw_date.strip()[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def parse_daily_list_payload(rows: list[dict[str, Any]] | None) -> list[CalendarSignal]:
    """Extract reverse splits from FINRA Daily List rows.

    Malformed rows are skipped, never fatal; the Daily List is upstream data
    we don't control. `ticker` is the pre-split symbol (`oldSymbolCode`);
    the temporary post-split symbol (e.g. BURUD) stays in `raw`.
    """
    if not isinstance(rows, list):
        return []
    signals: list[CalendarSignal] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ticker = row.get("oldSymbolCode")
        if not isinstance(ticker, str) or not ticker.strip():
            continue
        try:
            ratio = parse_ratio(row.get("reverseSplitRate"))
        except ValueError:
            continue
        if not ratio.is_reverse:  # 1:1 or a forward split mislabeled
            continue
        signals.append(
            CalendarSignal(
                ticker=ticker.strip().upper(),
                ratio=str(ratio),
                effective_date=_parse_date(row.get("exDate")),
                company=str(row.get("newSecurityDescription") or ""),
                raw=row,
            )
        )
    return signals


async def fetch_daily_list(
    lookback_days: int = 3, today: date | None = None
) -> list[dict[str, Any]]:
    """Fetch every Daily List row published in the last `lookback_days`.

    Filters by `dailyListDatetime` (not `dailyListDate`, which FINRA rejects
    with a 400). Reverse splits are filtered locally by the parser: a
    server-side compareFilter on `reverseSplitRate` returns a 500. Network
    and HTTP errors propagate to the caller.
    """
    today = today or date.today()
    start = today - timedelta(days=lookback_days)
    rows: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=30) as client:
        for page in range(MAX_PAGES):
            body = {
                "limit": PAGE_LIMIT,
                "offset": page * PAGE_LIMIT,
                "dateRangeFilters": [
                    {
                        "fieldName": "dailyListDatetime",
                        "startDate": start.isoformat(),
                        "endDate": today.isoformat(),
                    }
                ],
            }
            response = await client.post(
                FINRA_DAILY_LIST_URL,
                json=body,
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            batch = response.json()
            if not isinstance(batch, list):
                raise ValueError(f"unexpected FINRA payload type {type(batch).__name__}")
            rows.extend(batch)
            if len(batch) < PAGE_LIMIT:
                return rows
    raise RuntimeError(
        f"FINRA Daily List exceeded {MAX_PAGES} pages of {PAGE_LIMIT}; "
        "lookback window too large or pagination broken"
    )
