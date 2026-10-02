# ADR 0008: EDGAR Discovery in `src/`, Filing Judgment Stays in Prose

- **Status**: Accepted
- **Date**: 2026-10-02
- **Amends**: `specs/rsa-agent-plugin.md` non-goal "No EDGAR client, filing parser,
  issuer-type classifier, or round-up heuristic in `src/`" (narrowed to drop
  "EDGAR client"; the rest stands)

## Context

The RSA operator finds reverse splits from calendars: the Nasdaq splits calendar, and
since 2026-10-02 the FINRA OTC Daily List (`specs/primary-source-signals.md`). Both are
late. FINRA posts about one trading day before the ex-date, and the Nasdaq calendar lists
a split only once its date is set.

The issuer's SEC filing comes first. iTonic Holdings (ITOC) filed its first
reverse-split 6-K on 2026-08-26. A paid community alert went out on 2026-10-02 with a
last day to buy of 2026-10-05. A full-text search over EDGAR would have surfaced it five
weeks earlier.

The plugin spec kept every EDGAR interaction in the agent's prose. Its reasoning was
about judgment: deciding whether a split rounds up at the beneficial-owner level means
reading legal language, and code that guesses at that is a liability. That reasoning
does not cover finding the filings. A query for filings that mention "reverse stock
split" is the same kind of mechanical fetch as `signals/nasdaq.py`, and doing it in
prose meant the agent ran it by hand, if at all, on every review.

## Decision

1. `src/signals/edgar.py` is a **discovery** adapter. It searches EDGAR full-text search
   (8-K, 6-K, PRE/DEF 14A/14C), dedupes hits to one record per accession, and returns
   ticker, CIK, form, file date, 8-K items and document URL. It never extracts a ratio,
   a date or a fractional-share treatment.
2. Results land in a new `edgar_leads` table, not `calendar_signals`. A fresh filing
   often has no ratio, and `calendar_signals.ratio` is `NOT NULL` and part of the
   signal's dedupe key. A lead cannot be promoted into a buy.
3. The router exposes `scan_split_filings`, `find_split_filings(ticker)` and
   `dismiss_edgar_lead`. `find_split_filings` replaces the manual "resolve CIK, find the
   filing" step of the fractional-treatment reference.
4. The round-up verdict stays where it was: prose in
   `plugin/skills/rsa-operator/references/fractional-treatment.md`, applied by the agent
   to the filing text.

## Consequences

- The line between code and prose moves. It used to be "no EDGAR in `src/`"; now it is
  "`src/` may find filings, never interpret them". A future change that parses filing
  text in `src/` still needs its own ADR.
- `SEC_USER_AGENT` must be set: the SEC refuses generic User-Agents, and a personal
  contact address must not be hardcoded in this public repo. A missing value fails
  loudly with remediation text.
- Leads are noisy: about 75 filings a week mention a reverse split, many already on a
  calendar. Each lead reports `calendar_signal_count` so the agent can dismiss covered
  ones cheaply.
