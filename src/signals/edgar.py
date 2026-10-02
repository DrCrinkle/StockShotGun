"""SEC EDGAR full-text-search discovery adapter.

Discovery only: lists filings that mention a reverse split, and never judges
them. Ratio, date and fractional-share treatment are read by the agent from
the filing itself, per `plugin/skills/rsa-operator/references/
fractional-treatment.md` (ADR 0008). Storage lives in
`AutomationRecapStore.upsert_edgar_leads`; orchestration in the router.

EDGAR is the early-warning source: an issuer usually files the split (8-K
Item 5.03, a 6-K for foreign private issuers, or a PRE/DEF 14A/14C proxy)
days or weeks before it reaches the Nasdaq calendar or FINRA's Daily List.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import httpx

EDGAR_FTS_URL = "https://efts.sec.gov/LATEST/search-index"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

SOURCE_NAME = "edgar_fts"

# Domestic issuers announce in an 8-K or a proxy; foreign private issuers in a
# 6-K (ITOC's 1:16 split, 2026). Amendments (8-K/A etc.) arrive as the same
# root form and are kept.
FORMS = ("8-K", "6-K", "PRE 14A", "DEF 14A", "PRE 14C", "DEF 14C")

# "share consolidation" is how many foreign issuers phrase a reverse split.
QUERY = '"reverse stock split" OR "reverse share split" OR "share consolidation"'

# EDGAR FTS returns fixed pages of 100 hits, addressed with `from`.
PAGE_SIZE = 100
# Hard stop so a pagination bug can't loop forever against the SEC.
MAX_PAGES = 20
# SEC fair-access policy caps clients at 10 requests/second.
REQUEST_INTERVAL_S = 0.15
# EDGAR FTS throws intermittent 500s on pages that succeed on retry
# (observed 2026-10-02 on from=100); retry 5xx, never 4xx.
RETRIES = 3
RETRY_BACKOFF_S = 1.0

USER_AGENT_ENV = "SEC_USER_AGENT"

# display_names entries look like
#   "iTonic Holdings Ltd  (ITOC)  (CIK 0001970544)"
#   "CDT Equity Inc.  (CDT, CDTTW)  (CIK 0001896212)"
#   "Harrison Global Holdings Inc.  (CIK 0001984014)"   <- no ticker
_DISPLAY_RE = re.compile(
    r"^(?P<company>.*?)\s*(?:\((?P<tickers>[^()]*)\)\s*)?\(CIK\s*(?P<cik>\d+)\)\s*$"
)


@dataclass(frozen=True)
class SplitFiling:
    accession: str  # e.g. "0001213900-26-105209"
    cik: str  # 10-digit, zero-padded
    company: str
    tickers: tuple[str, ...]  # may be empty: not every filer has a symbol
    form: str
    file_date: str  # ISO YYYY-MM-DD
    items: tuple[str, ...]  # 8-K item codes, e.g. ("3.03", "5.03")
    url: str  # the first document of the filing seen in the results
    raw: dict[str, Any] = field(compare=False)

    @property
    def ticker(self) -> str | None:
        """Primary ticker: EDGAR lists the common stock first."""
        return self.tickers[0] if self.tickers else None


def user_agent() -> str:
    """SEC requires a descriptive User-Agent with a contact address and
    blocks generic ones. Configured, never hardcoded: this repo is public."""
    value = (os.getenv(USER_AGENT_ENV) or "").strip()
    if not value:
        raise RuntimeError(
            f"{USER_AGENT_ENV} is not set. SEC EDGAR requires a descriptive "
            'User-Agent with a contact address, e.g. "StockShotGun you@example.com". '
            "Add it to .env."
        )
    return value


def _parse_display_name(raw: Any) -> tuple[str, tuple[str, ...], str] | None:
    if not isinstance(raw, str):
        return None
    m = _DISPLAY_RE.match(raw.strip())
    if not m:
        return None
    tickers = tuple(
        t.strip().upper() for t in (m.group("tickers") or "").split(",") if t.strip()
    )
    return m.group("company").strip(), tickers, m.group("cik").zfill(10)


def _document_url(cik: str, accession: str, filename: str) -> str:
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{accession.replace('-', '')}/{filename}"
    )


def parse_search_payload(payload: dict[str, Any] | None) -> list[SplitFiling]:
    """Turn EDGAR FTS hits into one SplitFiling per accession.

    One filing yields several hits (main document plus exhibits); the first
    hit wins. Malformed hits are skipped, never fatal.
    """
    hits = (payload or {}).get("hits", {}).get("hits") if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        return []
    filings: dict[str, SplitFiling] = {}
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        source = hit.get("_source")
        hit_id = hit.get("_id")
        if not isinstance(source, dict) or not isinstance(hit_id, str):
            continue
        accession = source.get("adsh")
        if not isinstance(accession, str) or not accession or accession in filings:
            continue
        names = source.get("display_names") or []
        parsed = _parse_display_name(names[0] if names else None)
        if parsed is None:
            continue
        company, tickers, cik = parsed
        file_date = source.get("file_date")
        form = source.get("form")
        if not isinstance(file_date, str) or not isinstance(form, str):
            continue
        filename = hit_id.split(":", 1)[1] if ":" in hit_id else ""
        filings[accession] = SplitFiling(
            accession=accession,
            cik=cik,
            company=company,
            tickers=tickers,
            form=form,
            file_date=file_date,
            items=tuple(str(i) for i in source.get("items") or []),
            url=_document_url(cik, accession, filename) if filename else "",
            raw=source,
        )
    return list(filings.values())


async def _get_with_retry(
    client: httpx.AsyncClient, url: str, params: dict[str, str]
) -> httpx.Response:
    for attempt in range(RETRIES):
        response = await client.get(url, params=params)
        if response.status_code < 500 or attempt == RETRIES - 1:
            response.raise_for_status()
            return response
        await asyncio.sleep(RETRY_BACKOFF_S * (attempt + 1))
    raise AssertionError("unreachable")


async def _search(
    client: httpx.AsyncClient, params: dict[str, str]
) -> list[dict[str, Any]]:
    """Every hit for a query, page by page."""
    hits: list[dict[str, Any]] = []
    for page in range(MAX_PAGES):
        if page:
            await asyncio.sleep(REQUEST_INTERVAL_S)
        response = await _get_with_retry(
            client, EDGAR_FTS_URL, {**params, "from": str(page * PAGE_SIZE)}
        )
        payload = response.json()
        batch = payload.get("hits", {}).get("hits") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            raise ValueError("unexpected EDGAR FTS payload shape")
        hits.extend(batch)
        total = payload["hits"].get("total", {}).get("value", 0)
        if len(batch) < PAGE_SIZE or len(hits) >= total:
            return hits
    raise RuntimeError(
        f"EDGAR FTS exceeded {MAX_PAGES} pages of {PAGE_SIZE}; "
        "window too large or pagination broken"
    )


async def fetch_split_filings(
    lookback_days: int = 3,
    today: date | None = None,
    cik: str | None = None,
) -> list[SplitFiling]:
    """Filings mentioning a reverse split in the last `lookback_days`.

    With `cik`, searches that one issuer across all forms instead (the
    per-ticker lookup the operator skill needs before reading a filing).
    Network and HTTP errors propagate to the caller.
    """
    today = today or date.today()
    params = {
        "q": QUERY,
        "dateRange": "custom",
        "startdt": (today - timedelta(days=lookback_days)).isoformat(),
        "enddt": today.isoformat(),
    }
    if cik:
        params["ciks"] = cik.zfill(10)
    else:
        params["forms"] = ",".join(FORMS)
    async with httpx.AsyncClient(
        timeout=30, headers={"User-Agent": user_agent(), "Accept": "application/json"}
    ) as client:
        hits = await _search(client, params)
    filings = parse_search_payload({"hits": {"hits": hits}})
    return sorted(filings, key=lambda f: f.file_date, reverse=True)


def parse_company_tickers(payload: dict[str, Any] | None) -> dict[str, str]:
    """SEC company_tickers.json -> {TICKER: 10-digit CIK}."""
    if not isinstance(payload, dict):
        return {}
    mapping: dict[str, str] = {}
    for entry in payload.values():
        if not isinstance(entry, dict):
            continue
        ticker, cik = entry.get("ticker"), entry.get("cik_str")
        if isinstance(ticker, str) and isinstance(cik, int):
            mapping[ticker.upper()] = str(cik).zfill(10)
    return mapping


async def resolve_cik(ticker: str) -> str | None:
    """Ticker -> 10-digit CIK via SEC's ticker map, or None if unlisted
    (OTC shells and ADRs often have no entry)."""
    async with httpx.AsyncClient(
        timeout=30, headers={"User-Agent": user_agent(), "Accept": "application/json"}
    ) as client:
        response = await client.get(SEC_TICKERS_URL)
        response.raise_for_status()
        return parse_company_tickers(response.json()).get(ticker.strip().upper())
