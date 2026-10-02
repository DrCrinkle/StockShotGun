# Primary-source signals: FINRA OTC Daily List + SEC EDGAR

Status: 2026-10-02. Defaults accepted and implemented: FINRA adapter (`src/signals/finra.py`, in `signals scan` and router `scan_signals`), EDGAR discovery adapter (`src/signals/edgar.py`, `edgar_leads`, router `scan_split_filings` / `find_split_filings` / `dismiss_edgar_lead`), ADR 0008.

## Why

`calendar_signals` has one source today: the Nasdaq splits calendar (`src/signals/nasdaq.py`). It misses two things:

- **OTC reverse splits.** Nasdaq's calendar does not carry most OTC names, and those are where the odd round-ups live.
- **Early announcements.** A split is usually filed with the SEC (8-K Item 5.03, 6-K, PRE/DEF 14A/14C) days or weeks before it reaches any calendar.

Paid community alert feeds were evaluated and rejected. Their terms forbid automated collection, and their public spreadsheets stopped updating in 2023. The fix is to read the same primary sources those communities read.

## Sources (verified live 2026-10-02, no API key needed for either)

### FINRA OTC Daily List

- `POST https://api.finra.org/data/group/otcMarket/name/otcDailyList`, `Content-Type: application/json`, body:
  `{"limit": 1000, "dateRangeFilters": [{"fieldName": "dailyListDatetime", "startDate": "YYYY-MM-DD", "endDate": "YYYY-MM-DD"}]}`
- Returns JSON rows. Relevant fields: `dailyListDatetime`, `dailyListReasonDescription` (e.g. `"Reverse Split/CUSIP Change"`), `reverseSplitRate` (e.g. `"1:40"`, also decimals like `"1:2.5"`), `exDate`, `oldSymbolCode`, `newSymbolCode` (the temporary `D` suffix, e.g. `BURU -> BURUD`), `newSecurityDescription`.
- Gotchas found while probing:
  - The date field is `dailyListDatetime`, not `dailyListDate`. The wrong name returns 400 "fields are not available".
  - A `compareFilters` GREATER-than-empty filter on `reverseSplitRate` returns 500. Filter locally instead: keep rows where `reverseSplitRate` is non-null or the reason contains "Reverse Split".
  - Paginate with `offset` until a page comes back shorter than `limit`.
- Lead time is short. FINRA posts roughly one trading day before the ex-date. This source covers OTC and confirms dates; it does not give early warning.

### SEC EDGAR full-text search

- `GET https://efts.sec.gov/LATEST/search-index?q=<phrase>&forms=<csv>&dateRange=custom&startdt=YYYY-MM-DD&enddt=YYYY-MM-DD`
- The SEC requires a descriptive `User-Agent` with a contact address on every request (configure it; never hardcode a personal address in this public repo). Stay under 10 req/s.
- Returns Elasticsearch-shaped JSON in `hits.hits[]._source`: `display_names` (company plus tickers plus CIK, e.g. `"iTonic Holdings Ltd  (ITOC)  (CIK 0001970544)"`), `form`, `file_date`, `items` (8-K item codes such as `3.03,5.03`), `ciks`. `_id` is `<accession>:<document filename>`.
- Phrases that worked: `"reverse stock split"` (132 8-K hits in the week to 2026-10-02), `"reverse share split" OR "share consolidation"` (foreign issuers).
- Forms to cover: `8-K`, `6-K` (foreign private issuers; ITOC announced its 1:16 split via a 6-K on 2026-09-30, not an 8-K), `PRE 14A`, `DEF 14A`, `PRE 14C`, `DEF 14C`.
- One filing produces several hits (main document plus exhibits). Dedupe on accession number.

## Design

Both adapters follow the `nasdaq.py` contract: a pure source layer that only fetches and parses. Storage stays in `AutomationRecapStore`, orchestration in the `signals` CLI and the router's `scan_signals`.

1. **`src/signals/finra.py` writes to `calendar_signals`.** Source name `finra_otc_daily_list`. A FINRA row has everything the schema needs: a ticker (use `oldSymbolCode`, and keep `newSymbolCode` in `raw` for the post-split sweep), a ratio normalized to `N:D`, and `effective_date` from `exDate`. Unlike Nasdaq, it keeps decimal ratios. Poll the last 3 days, every weekday after 17:00 ET.

2. **`src/signals/edgar.py` is a discovery adapter: it lists filings and never judges them.** It returns `{ticker, cik, form, file_date, accession, items, url}` per filing. It does **not** extract the ratio, date or fractional treatment. That judgment stays in prose in `plugin/skills/rsa-operator/references/fractional-treatment.md`, as `specs/rsa-agent-plugin.md` already requires.
   - Exposed as a router MCP tool, `find_split_filings(since, ticker=None)`. It replaces Stage 2 steps 1–2 of the operator skill (resolve CIK, find the filing), which the agent currently does by hand.
   - Daily scan: filings whose ticker has no `calendar_signals` row become **early leads**, and the agent reviews them.

## Decisions needed (recommended default first)

1. **Where EDGAR leads live.**
   - **Default:** a new `edgar_leads` table (accession UNIQUE, ticker, cik, form, file_date, status). It stays out of `calendar_signals`, whose `ratio` column is `NOT NULL` and whose key (`source|ticker|ratio|effective_date`) can't represent a filing with no ratio yet.
   - Alternative: make `ratio` nullable and key EDGAR rows on accession.
2. **This amends a non-goal.** `specs/rsa-agent-plugin.md` says "No EDGAR client, filing parser … in `src/`."
   - **Default:** write ADR 0008 narrowing that line to "no filing *parser* or round-up heuristic in `src/`". A discovery client that only lists filings is mechanical, the same kind of thing as `nasdaq.py`.
3. **Cross-source duplicates.** The same split will appear from Nasdaq, FINRA and EDGAR, because the dedupe key includes `source`.
   - **Default:** leave the ledger per-source and dedupe in `scan_signals` output by `(ticker, effective_date)`, listing every source on the merged item.
   - The agent's review table already groups by ticker.

## Tests

Follow the existing `nasdaq.py` tests:

- Parser tests against recorded payloads (FINRA page with mixed reasons; EDGAR page with exhibit duplicates and a 6-K).
- Malformed rows are skipped, never fatal.
- A fetch failure returns `{"ok": false, ...}` from `scan_signals`; it does not raise.

No live network in CI.
