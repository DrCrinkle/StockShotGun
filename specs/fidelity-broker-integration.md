# Spec: Fidelity broker integration (HTTP-first, browser only for login)

- **Status**: Proposed design (2026-08-29). Reads validated live; order endpoint captured, order semantics partly open (see The open gap).
- **Relates**: ADR 0004 (broker registry single source), ADR 0006 (engine as core), `src/brokers/sofi.py` (curl_cffi precedent), `src/brokers/wellsfargo.py` (cookie-jar precedent)
- **Non-goal**: a fourteenth zendriver broker. Wells Fargo and Chase keep a browser hot for the whole session; this one does not.

## Problem

Fidelity has no public retail trading API, which normally forces the Wells Fargo / Chase
shape: a `~1,200`-line client that holds a browser open for every holdings read and every
order. That shape is slow, fragile, and on this host it cannot run unattended, because a
headed browser needs a human at the physical screen.

The question this spec answers: how much of Fidelity can be done over plain HTTP, and how
rarely can we touch a browser?

## Evidence

All measured 2026-08-29 against a live logged-in session on taylor-pc. Reproduce with
`scripts/fidelity_cookie_probe.py` plus the capture scripts described under Testing.

| Question | Result |
|---|---|
| Does a pickled cookie jar survive a fresh **headless** browser? | Yes. Landed on `/ftgw/digital/portfolio/positions`, title "Portfolio Positions", logout link present, 84 table rows |
| Does the positions API answer **curl_cffi**? | Yes. `POST /ftgw/digital/positions/poswebex/api/positions` → `200`, ~34KB JSON |
| Does it work from a **cold process with no browser at all**? | Yes. 2/2 calls `200`, 41 rows across 4 accounts, 20s apart |
| Does a pure-HTTP session stay authenticated? | Yes. `GET` of the positions page → `200`, ~323KB, no `/prgw/` redirect |
| Is `x-csrf-token` required? | For positions, yes: omitting it returns `403`. `multicontent` and `GetCustomize` return `200` without it |
| Is the CSRF token a cookie, or in the served HTML? | Neither. It is minted client-side, so it must be harvested from a live page |
| Can the request body be minimised? | No. `{"accts": [...]}` alone and `{}` both return `500`. The full 10-key body is required |

Two incidental findings worth recording:

- The logged-out bounce is `/prgw/digital/signin/retail?AuthRedUrl=<original destination>`.
  Authentication checks **must** test `urlsplit(url).path`, never the whole URL: the
  destination survives inside the query string, so a naive substring test on the full URL
  reports a logged-out redirect as a success. This produced a false `PASS` during the probe.
- Fidelity serves an Akamai Bot Manager sensor endpoint (an opaque `POST` to a
  randomised path under `digital.fidelity.com`). `curl_cffi`'s `impersonate="chrome"`
  TLS fingerprint is therefore load-bearing, exactly as it is for SoFi. Plain `httpx`
  is not a substitute here.

## Decision

**Fidelity is an HTTP broker with a browser escalation ladder.** The browser is a login
tool and an occasional token-harvest tool. It is not a runtime dependency of any read or
any order.

### L0 — hot path, `curl_cffi` only

`FidelityClient` performs holdings and orders over `curl_requests` with
`impersonate="chrome"`, exactly as `src/brokers/sofi.py` does. It reads:

- `tokens/fidelity_cookies.pkl` — the cookie jar (mode `600`, `tokens/` is gitignored)
- `tokens/fidelity_ctx.json` — cached `x-csrf-token`, the request body template, and a
  `harvested_at` timestamp (new file, same permissions)

It never constructs a browser. This is the path every CLI, TUI, and MCP call takes.

### L1 — headless re-harvest, no credentials

Triggered only when L0 sees a `403` or a `/prgw/` bounce. `FidelitySession` opens one
headless zendriver page against the positions URL, intercepts the outgoing positions
`POST` via `cdp.network.RequestWillBeSent`, re-caches the CSRF token and body template,
re-saves the refreshed jar, and hands control back to L0 for one retry.

No credentials are involved, so this is safe to run unattended.

### L2 — interactive login, human required

Only when L1 also fails, meaning the jar itself is dead. The client **raises with a clear
instruction to run `./stockshotgun fidelity-login`** and stops.

It must never fall through to an automated login. This is the one place Fidelity differs
from Wells Fargo, which does fall through: Fidelity's login issues an MFA challenge, and a
headless browser has nobody to answer it. A silent fall-through there converts a
"credentials expired" condition into a hang or an empty holdings list, and an empty
holdings list is dangerous — the post-split sweep reads absence of shares as a state to
act on.

## Architecture

New file `src/brokers/fidelity.py`, three collaborating pieces:

- `FidelitySession` — owns the two state files, the escalation ladder, and
  `is_authenticated()`. The only component that knows a browser exists.
- `FidelityClient` — `get_holdings(ticker=None)`, `trade(side, qty, ticker, price)`,
  `validate()`. Pure HTTP. Asks the session for `(cookies, headers, body_template)`.
- Module-level wrappers `fidelityTrade`, `fidelityGetHoldings`, `fidelityValidate`,
  `get_fidelity_session`, matching the registry's expected symbol shape.

Reused as-is: `rate_limiter.wait_if_needed("Fidelity")`, `broker_event` for logging,
`browser_utils.create_browser` / `stop_browser` / `navigate_and_wait` for L1 only.

No changes to `browser_utils.py` are required. The persistent-`user_data_dir` idea
explored early on is explicitly **not** adopted: the cookie jar proved sufficient.

### Registry entry (ADR 0004)

One `BrokerSpec` in `src/brokers/registry.py`:

- `multi_account=False` and `account_scoped_trade=False`. Fidelity's positions request
  carries all accounts in a single body rather than one call per account, so it is an
  account-blind trade fn in the registry's terms. Pairing `multi_account=True` with an
  account-blind trade fn is the documented N² live-order hazard; this spec avoids it.
- `requires_mfa=True` (login only, not per-order).
- `supports_fractional=True` — Fidelity offers fractional trading. This is metadata only;
  RSA buys 1 whole share.

Plus a `RateLimiter.BROKER_LIMITS` entry in `src/brokers/base.py` and a credential block
in `src/setup.py` (`FIDELITY_USER`, `FIDELITY_PASS`).

### New CLI command

`./stockshotgun fidelity-login` — headed, interactive, one-time. Mirrors the existing
one-time-mint ergonomics of `./stockshotgun webull-token` (`src/main.py:610`). Prototyped
as `scripts/fidelity_cookie_probe.py`, which should be folded into the CLI and deleted.

On this host the command needs `DISPLAY=:0` and the session's `XAUTHORITY`
(`/run/user/1000/xauth_*`, randomised per session — discover it, never hardcode it).

## The order path

Captured 2026-08-29 from an operator-driven order on a live account, via
`scripts/fidelity_trade_capture.py`. **Requests only were recorded, not responses.**

Observed lifecycle on the trade ticket, in order:

```
POST /ftgw/digital/trade-equity/getquote               {"symbols": "<TICKER>"}
POST /ftgw/digital/trade-equity/commissioncalculator   {"orderDetails": {...}}
POST /ftgw/digital/trade-equity/placeOrder             {"orderDetails": {...}}
```

`placeOrder` is an `XHR` `POST` carrying `Content-Type: application/json`,
`Accept: application/json`, a `Referer` of the order-entry page, and the same
`X-CSRF-Token` the positions call uses. That last point matters: **one cached CSRF
token covers both reads and orders**, so the L0/L1 design needs no separate token
path for trading.

`orderDetails` has 18 fields. The ones that carry meaning for RSA:

| Field | Observed | Meaning |
|---|---|---|
| `orderAction` / `orderActionCode` | `"S"` | `S` sell, `B` buy (both fields set, same value) |
| `priceTypeCode` | `"M"` | market. A limit order is expected to set this and `limitPrice` |
| `qty` / `qtyTypeCode` | `1` / `"S"` | quantity, in shares |
| `tifCode` | `"D"` | day order |
| `condition` | `"N"` | no conditional |
| `acctNum` / `acctName` | account-specific | the target account, one per request |
| `previewInd` / `confInd` | `true` / `true` | both true on the submitted call |
| `confNum` | 8-char alphanumeric | see below |
| `limitPrice` / `stopPrice` / `routeCode` / `acctTypeCode` | `null` | unset for a market order |

Note that `acctNum` is per-request. Unlike the positions read, which takes every
account in one body, an order targets exactly one account. Fidelity is therefore a
genuine multi-account broker at the order layer, and a future migration to
`multi_account=True` plus `account_scoped_trade=True` is the correct end state.
This spec keeps both `False` for the first version, because that pairing must be
migrated together or it multiplies live orders.

### Two open questions, both blocking a safe `trade()`

**1. Where does `confNum` come from?** It is present on the submitted call but no
captured request produces it, and the capture stored requests only. Ruled out by
direct replay on 2026-08-29: `commissioncalculator` returns 84 bytes with no
confirmation-shaped field, so it is **not** the issuer.

Two hypotheses remain, and they have opposite consequences:

- **Preview is `placeOrder` itself**, called with `confInd: false`, returning the
  `confNum` that the confirm call then echoes. This fits `previewInd` and `confInd`
  being independent booleans. If so, `trade()` is a two-call sequence.
- **`confNum` is a client-generated nonce** (it is 8 uppercase alphanumerics). If so
  there is nothing to fetch, `trade()` is a single call, and writes are unblocked
  immediately.

A preview-only capture with response recording separates them at zero cost: drive to
Preview and watch for a `placeOrder` with `confInd: false`. If one fires, hypothesis
one holds and its response body hands over the answer. If none fires, the value is
client-side.

**2. Is `confNum` an idempotency key?** The capture contains **two byte-identical
`placeOrder` requests**, same `confNum`, and the operator confirmed a single order.
That is consistent with server-side deduplication on `confNum`, but it is equally
consistent with a duplicate that simply lost a race. This is not a detail we can
guess at: if `confNum` is not idempotent, a retry in `trade()` double-executes, and
for a post-split sweep a double-sell is the worst available outcome.

Until both are answered, `trade()` stays unwritten and this spec stays Proposed.

**Resolving them costs nothing.** A preview-only capture, driven to the
Preview Order screen and stopped before submit, plus response-body recording added
to the capture script (`cdp.network.ResponseReceived` and `get_response_body`),
separates the two hypotheses above. Only question 2's negative case would need
another live order.

## Security and privacy

- Both state files live under `tokens/`, which is already in `.gitignore`, and are written
  at mode `600`.
- Account numbers, cookie values, and the CSRF token must never be logged, printed, or
  committed. Diagnostics report structural facts only (row counts, status codes, account
  counts), which is the convention the probe scripts already follow.
- This repository is public. No captured session artifact belongs in it.
- `tokens/fidelity_trade_capture.json` holds raw order bodies including account
  numbers. It is gitignored and mode `600`, and must be deleted once the two open
  questions above are closed.

## Testing

- `tests/test_fidelity.py` — unit tests over the escalation ladder with the HTTP layer
  faked: L0 success, `403` → L1 → retry success, L1 failure → loud `L2` raise. No network.
- A `placeOrder` body-construction test asserting `orderActionCode` tracks
  `orderAction`, that a market order leaves `limitPrice` null, and that a limit order
  sets both `priceTypeCode` and `limitPrice`. Pure construction, no network.
- A regression test for the path-only authentication check, asserting that
  `/prgw/digital/signin/retail?AuthRedUrl=...portfolio/positions` reads as **not**
  authenticated. This is the exact bug the probe hit.
- `tests/test_plugin_package.py` already guards that documented repo paths exist; the new
  CLI command and file paths named here fall under that guard once wired.
- Live verification stays manual and operator-present, per ADR 0006's dry-run doctrine.
