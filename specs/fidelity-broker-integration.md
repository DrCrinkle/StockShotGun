# Spec: Fidelity broker integration (HTTP-first, browser only for login)

- **Status**: Accepted (2026-08-29). Reads validated live; order endpoint and its
  semantics captured, with one hard constraint on retries (see The order path).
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

### L2 — headless push login, then a human

Only when L1 also fails, meaning the jar itself is dead.

*Amended 2026-12-17.* The original design raised here unconditionally, on the assumption
that Fidelity's MFA challenge needs a human at a screen. The operator is content to approve
a login with a tap on their phone, as Robinhood's device approval already works, so when
`FIDELITY_USER`/`FIDELITY_PASS` are set the session first makes **one headless login per
process**: it fills the credentials, chooses Fidelity's push-notification 2FA option, prints
that an approval was sent to the phone and how long it waits, and waits (bounded) for the
tap. On approval it saves the jar and context exactly as `fidelity-login` does and the read
is retried once. It never answers an SMS or authenticator code.

Every other outcome — no credentials, no push option offered, rejected credentials, no tap in
time, or the per-process attempt already spent — **raises with a clear instruction to run
`./stockshotgun fidelity-login`**. The once-per-process cap keeps a dead session from
spamming the phone or tripping a lockout. Whatever happens, a failure never degrades to an
empty holdings list: the post-split sweep reads absence of shares as a state to act on.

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
`Accept: application/json`, a `Referer` of the order-entry page, and an
`X-CSRF-Token` header.

**Correction (2026-08-29, live).** An earlier revision of this spec claimed one
cached token covers both reads and orders. That was inferred from seeing the same
header *name* in the capture and was never tested against the *value*. It is
wrong: `placeOrder` returns **HTTP 403** with the token this module harvests,
both when stale and when freshly re-harvested, while the positions read using the
very same token succeeds. The token appears to be scoped to the page that issued
it, and the harvest currently reads it from the positions page. A trade-page
token harvest is required before `trade()` can work. The only CSRF-shaped cookie
visible on the trade page is `PORTSUM_XSRF-TOKEN`, whose name suggests portfolio
scope, which is consistent with the theory.

**Resolved the same day.** Fidelity issues a separate CSRF token per front-end
app; a single jar carries `portsum_.csrf`, `_ap126216-pwe.csrf`,
`_tradecontainer.csrf` and `_brkg.<id>.equitytradeticket.csrf` at once. Six
candidate tokens were tested against the read-only `getquote` endpoint and all
six returned 403, including the one that authenticates the positions read. Only a
token lifted from a live trade-ticket request returned 200.

`FidelitySession.harvest_trade_token()` therefore loads the trade page, types a
symbol, and reads `x-csrf-token` off the resulting `autosuggest` request. It
clicks nothing and creates no order. The jar is re-saved from that same browser
session, because the token is only valid alongside those cookies.

`FidelitySession.trade_token()` then **validates** the cached token against
`getquote` before returning it. That ordering is load-bearing rather than
cosmetic: because `trade()` must never retry a `placeOrder`, a bad token has to
surface as a clean pre-flight failure instead of an ambiguous half-sent order.

**RETRACTED.** An earlier revision of this section claimed nine market sells were
"placed... every one HTTP 200". The HTTP 200s were real; the orders were not.
Fidelity's own activity page showed **none** of the nine existed. What actually
happened: `placeOrder` answered 200 with a body keyed `place`, which matched
neither the confirmation-shaped keys nor the error-shaped keys in
`_order_outcome`, and that function's final branch returned success for any
otherwise-unrecognised 200. Its docstring had flagged the success shape as
inferred rather than observed and asked for the first live order to tighten it;
the 200s were then read as confirmation instead. Both mistakes are the same one:
treating a transport status as an application outcome.

**The real response contract, finally observed 2026-08-29.** Fidelity answers
**HTTP 200 for a rejected order** and puts the verdict in the body:

```json
{"place": {"orderConfirmDetail": {"respTypeCode": "E", "errorCategories": ["UNKNOWN"],
                                  "priceDetail": {"price": 0, "askPrice": 0}},
           "orderConfirmMsgs": {"orderConfirmMessage": [
               {"type": "error", "code": "2999",
                "detail": "Code=000972,Text=We are unable to process your order at this time..."}]}}}
```

`respTypeCode` is authoritative: `E` is a rejection. Every one of the nine sells
was being **rejected** by Fidelity, not lost. `_order_outcome` now reads that
field and the `type: "error"` messages, with the body above pinned as a test
fixture.

**SOLVED.** The order flow has a stage this module was missing entirely:

```
POST /ftgw/digital/trade-equity/previewSrvc   {"orderDetails": {... confInd: false}}
   -> {"preview": {"orderConfirmDetail": {"respTypeCode": "V",
                                          "confNum": "2C106V5Z",
                                          "priceDetail": {...}}}}
POST /ftgw/digital/trade-equity/placeOrder    {"orderDetails": {... confNum: "2C106V5Z",
                                                                confInd: true}}
```

`confNum` is **server-issued**, not a client nonce. The earlier "client-generated"
conclusion came from captures that recorded requests only, so the response that
issues it structurally could not appear. The ticket's own JS bundle settles it:
`baseOrderDetail.confNum = orderConfirmDetail.confNum` copies the value out of a
response. The endpoint list also lives in that bundle, as `APP_BASE_URL + "/..."`
string literals -- `previewSrvc`, `placeOrder`, `orderStatus`, `replacePreview`,
`saveOrder`, `taxlots` and more. Reading the bundle would have found this hours
earlier than capturing traffic did.

`respTypeCode` is `V` for a validated preview and `E` for a rejection. Warnings
are not failures: a market order previewed out of hours returns code `000915`
saying it will trade at the next open, which is the intended behaviour and is
logged rather than treated as an error.

Preview is non-committal and therefore safe to repeat, which is what lets the
never-retry rule survive: `_place_one` previews, takes the issued `confNum`, and
then sends `placeOrder` exactly once.

**Verified live 2026-08-29** against Fidelity's own activity page, not against an
HTTP status: a COPR sell moved the pending count from 0 to 1.

Why the earlier rejection happened. The rejected response carries `price: 0`,
`askPrice: 0` and `valOfOrder: 0`, so the server had no pricing context for the
order. The leading hypothesis is that `placeOrder` requires the preceding
`getquote` and `commissioncalculator` calls **in the same session** to establish
that context, which the browser always does and this module never did. Error
`000972` is generic, so this is inference, not fact, until the full sequence is
tried end to end.

`_order_outcome` also **fails closed** — an unrecognised 200 body is UNKNOWN, so
`trade()` raises `FidelityOrderAmbiguous` rather than reporting a fill it cannot
see. The meaning of the `place` payload is still unknown, so **the write path is
unverified and must be treated as non-working** until one order is placed with
its full response body captured.

### `trade()` places exactly ONE order per call

Even when a sell resolves to four holding accounts, `trade()` submits a single
leg and logs that the caller should re-run to reach the others. That follows from
`multi_account=False` / `account_scoped_trade=False`: the engine sends one leg and
the module must not silently expand it into four live orders. Callers that want
every account either re-run, or build per-account orders explicitly. Migrating
both registry flags together removes the asymmetry, and is still the end state.

### Order verification: `/orderStatus`

`POST /ftgw/digital/trade-equity/orderStatus` with `{"accountNum", "orderId"}`
returns one order by confirmation number: status (`Open`/`Executed`/`Cancelled`),
quantities executed and remaining, cancelability, and a human description.
Read by `FidelityClient.get_order_status(account_num, order_id)`, which keeps
only the status.

`_place_one` now calls it after a successful `placeOrder` and only stands behind
the success if Fidelity can find the order. This exists because an HTTP 200 was
twice mistaken for an outcome.

Two limits worth stating. A confirmation number that does not exist returns
**HTTP 500**, not `isNotFound`, so a failed lookup cannot prove absence and is
treated as placed-but-unconfirmed rather than failed. And this endpoint takes one
order id at a time, so it verifies known orders and does not enumerate open ones.

### Still open: `fidelityGetOrders` (enumeration)

`POST /ftgw/digital/activityapi/api/v1/transactions/pending` is the open-orders
endpoint, and it authenticates with `appId`/`appName` headers rather than
`X-CSRF-Token`. It returns **500 even when a captured request is replayed
byte-for-byte** with a live jar, so something session-bound is missing. Reading
open orders matters for the sweep -- knowing a sell is already pending is what
stops a double-sell -- so this is worth solving, but it is unbuilt.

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

### `confNum` is client-generated, and that resolves both questions

Settled 2026-08-29 by an operator-driven preview capture with response-body
recording (`scripts/fidelity_preview_probe.py --watch`):

- Preview genuinely ran: `getquote` returned 854 bytes and `commissioncalculator`
  84 bytes, matching an independent `curl_cffi` replay of the same endpoint.
- **No `placeOrder` call fired on preview.** This is a request-level fact and does
  not depend on response capture at all, which makes it the strongest evidence here.
- The literal strings `confNum` and `confirmation` appear **zero** times anywhere in
  the capture, including in every response body that was recovered.

So no server call issues the value. `confNum` is minted client-side, and
`trade()` is therefore a **single** `placeOrder` call. Preview is a pure client-side
render plus a commission lookup; it is not a server-side order stage.

**The retry rule, which is a hard constraint rather than a preference.** Whether
Fidelity deduplicates on `confNum` is still unknown and does not need to be known,
because we own the value:

- Mint exactly one `confNum` per logical order and reuse it verbatim on any retry.
  If Fidelity dedupes, retries are then safe. If it does not, a retry is at least
  distinguishable in the audit log rather than an anonymous second order.
- **`trade()` must never retry a `placeOrder` automatically.** A timeout or a
  connection reset is not evidence the order failed to reach Fidelity. Surface the
  ambiguity as a failed leg with a distinct reason and let the operator reconcile.
  The post-split sweep treats an unsold position as work to redo, so a silent
  duplicate sell is the worst failure available in this system.

A capture caveat worth recording: 3 of 12 response bodies were recovered, the rest
being duplicate requests or bodies already evicted from the CDP buffer. Both calls
that matter came through with real content.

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
