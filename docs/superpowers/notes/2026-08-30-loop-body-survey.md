# Loop-body survey — account-scoped migration (ADR 0007)

Read on 2026-08-30, branch `feat/account-scoped-brokers`. Source of truth is the
code in `src/brokers/`, not the AST survey in `specs/account-scoped-brokers.md`,
which only established that a loop exists. Account counts are corroborated
against `rsa_positions` in `logs/automation.sqlite3` (read directly; no live
broker calls were made for this survey).

| Broker | Multi-account? | Single-account helper exists | account_ids in session | Step 1 cost | Step 2 cost |
|---|---|---|---|---|---|
| Robinhood | Yes — 3 (ledger) | Yes, but takes the account **dict** | **No** — session is the bool `True` | Low | Medium — session shape change |
| Tradier | **Undetermined** — no ledger rows | No — inline POST | **Yes** | Low | None — already done |
| TastyTrade | Yes — 3 (ledger) | No — inline `account.place_order` | No — session is an SDK `Session` | Medium | High — SDK-object session |
| Public | Yes — 3 (ledger) | No — inline, but self-contained | **Yes** | Low | None — already done |
| Firstrade | Yes — 3 (ledger) | No — inline, and **compound** | No — session is an `FTSession` | High — breaks 1 leg = 1 order | High — SDK-object session |
| Schwab | **Undetermined** — no ledger rows | No — inline | **No** — session is the schwab-py client | Medium — hashValue/accountNumber split | High — SDK-object session |
| SoFi | Reported 3 (live read; unverified here) | **Yes** — takes a real `account_id` | No — session is a credentials dict | Low | Medium-high — auth is lazy by design |
| Webull | **Undetermined** — no ledger rows | No — inline nested loop | **Yes** (flat across profiles) | Medium — profile→token reverse map | Low-medium — flat list vs `profile:account` key |

## Corrections to the evidence this survey was given

**The `session_manager_accounts` docstring is wrong two ways out of four, and
incomplete two more.** It claims Fennel, Robinhood, Schwab and Webull populate
`session["account_ids"]`. Verified against each initializer:

- **Fennel** — true (`src/brokers/fennel.py:get_fennel_session`).
- **Webull** — true (`src/brokers/webull.py:get_webull_session`), with a caveat
  below about the flat list.
- **Robinhood** — **false**. `get_robinhood_session` sets
  `session_manager.sessions["robinhood"] = True  # RH uses global state`.
- **Schwab** — **false**. `get_schwab_session` stores the schwab-py client
  object.
- **Tradier** — populates `account_ids` and is **not listed**.
- **Public** — populates `account_ids` and is **not listed**.

For Robinhood and Schwab the failure is silent: `session_manager_accounts`
guards on `isinstance(session, dict)`, so a bool and a client object both fall
through to `["primary"]` without a word. The stale claim is repeated in
`specs/account-scoped-brokers.md` § Evidence and is load-bearing in ADR 0007's
open question ("Robinhood, Schwab and Webull already populate `account_ids`,
which removes step 2 for them"). It does not remove step 2 for Robinhood or
Schwab; it removes it for Tradier and Public instead.

**BBAE and DSPAC do not have one account each.** The ledger shows one distinct
`account_id` for both, and that id is the string `"primary"` — the blind-dispatch
placeholder. It is evidence that those brokers are account-blind, not evidence of
their account count, which remains unknown. (Both are out of scope for this plan;
noted so the number is not carried forward as a fact.)

Everything else in the evidence given checked out: Chase 3, Fennel 3, Firstrade
3, Public 3, Robinhood 3, TastyTrade 3, WellsFargo 3, and no rows at all for
Tradier, Schwab, Webull, SoFi or Fidelity.

## The constraint the table does not show

After migration the dispatch `account_id` comes from `session["account_ids"]`,
the acceptance rows in `rsa_positions` carry that same id, and `run_sweep`
reconciles those rows against the keys of the broker's holdings dict. So a
migrated broker needs **one id namespace shared by the session, the trade path
and the holdings key**. Three of the eight do not obviously have that, and it is
the single largest hidden cost in the table.

## Per broker

### Robinhood

`robinTrade` builds `base_order_args` once and fans out with
`asyncio.gather` over `_submit_order_for_account(account, order_function,
base_order_args, side, ticker)` — a real single-account helper, but it takes the
whole account dict, because it reads both `account["account_number"]` and
`account["brokerage_account_type"]` (the latter only for the log line). Accounts
come from `_get_robinhood_accounts()`, a fresh `rh.account.load_account_profile`
call memoized in `api_cache`, not from the session.

Step 1 is a lookup: select the matching dict from `_get_robinhood_accounts()` by
`account_number`, plus a not-found branch. Step 2 is a session shape change from
`True` to a dict — the `if not session` guards all still work, but the bool is a
deliberate marker that robin_stocks keeps auth in module globals, so the change
needs a comment saying the dict carries no credentials. Namespace is clean:
`account_number` is what the helper places under and what
`_collect_account_holdings` keys by, and the ledger's Robinhood ids are in that
format.

### Tradier

The loop body is inlined — headers and order type are hoisted above the loop,
and each iteration is one `http_client.post` to
`/v1/accounts/{account_id}/orders` inside a try. Extracting it into a
`_tradier_submit_order(token, account_id, ...)` returning a bool is close to
mechanical, exactly the `_fennel_submit_order` shape. Step 2 is already done:
`get_tradier_session` fetches `/v1/user/profile` and caches
`{"token", "account_ids"}` (also into `api_cache`, so a stale cached profile is a
thing to watch). Namespace is consistent — `account_number` in both the trade URL
and the holdings key.

The blocker is criterion (a): nothing in the ledger says whether this login has
more than one account. If it has one, Tradier is out of scope per the ADR.

### TastyTrade

Fully inlined: accounts come from `await Account.get(session)` on every trade,
the `NewOrder` is built once above the loop, and each iteration calls
`account.place_order(...)` and parses `placed_order.order.status.value` against
`["Received", "Routed"]`. Scoping means matching `account.account_number` against
the requested id and handling not-found.

Step 2 is the expensive one. The session **is** a `tastytrade.Session` object,
passed straight into `Account.get`, `Equity.get`, `place_order` and
`get_positions`. Populating `account_ids` means wrapping it in a dict and
touching every consumer in the module. Namespace is fine (`account_number` both
sides), and the account count is confirmed at 3.

### Firstrade — ruled out explicitly

Firstrade has three confirmed accounts and was overlooked when ADR 0007's open
question was drafted, so it gets a reason rather than a pass-over.

Its loop body is not one order per account. When `symbol_data.last < 1.00` — the
price regime almost every RSA play lives in — a buy is inflated to
`max(qty, 100)` and, on success, immediately followed by a second `place_order`
selling the excess `adjusted_qty - qty` back. That is two live orders per
account from one leg, which is precisely the accounting the migration exists to
remove: a scoped `firstradeTrade` would return one leg result for two orders, so
per-leg tokens, limits and audit rows would still be understated at exactly the
prices RSA trades at.

Migrating Firstrade is therefore not "hoist the loop body" — it is first
deciding what the excess-share sell is in a per-account world (its own leg? a
suppressed side effect?), which is a design question this plan has not asked. On
top of that, the session is an `FTSession` object and account numbers come from a
fresh `FTAccountData(ft_ss).account_numbers` call, so step 2 carries the same
SDK-object cost as TastyTrade and Schwab. Worst step 1 of the eight; last in the
ranking.

### Schwab

Inlined loop over `c.get_account_numbers().json()`, placing with
`account["hashValue"]` while printing `account["accountNumber"]`.
`schwabGetHoldings` keys by `accountNumber`. So Schwab has **two** identifiers,
and the one the engine would carry (whatever lands in `rsa_positions`) is not the
one `place_order` takes. A scoped `schwabTrade` must resolve accountNumber →
hashValue on every call, from a fresh `get_account_numbers` — which is a real
network dependency inside the placement path, and a decision about which id is
canonical.

Step 2 is the SDK-object session again: `sessions["schwab"]` is the schwab-py
client, so `session_manager_accounts` returns `["primary"]` today and would keep
doing so until the session is wrapped. Account count undetermined.

### SoFi

The best helper of the eight and the worst namespace risk.

`_sofi_place_order(symbol, quantity, limit_price, account_id, order_type,
cookies, csrf_token)` already takes a real `account_id` and returns
`(ok, error_text)`. Step 1 is close to free — with two wrinkles. The loop body
also does a per-account buying-power precheck against
`account.get("accountBuyingPower")` from the funded-accounts payload, so a scoped
call still has to fetch funded accounts (or drop the check, which would be a
behavior change); and the `"cannot be traded" -> break` early-exit is meaningless
in a single-account call and should not be carried over.

Step 2 is awkward by design. `get_sofi_session` deliberately does no
authentication — it stores username, password, TOTP secret and a cookie path,
and auth happens lazily in `_sofi_get_cookies` on first use. Populating
`account_ids` at init would force a login (browser or cookie replay) into session
initialization, which is why it is not there. The alternative is lazy population
on first authentication, which is a new pattern the pilot would be inventing.

The namespace risk is the disqualifier for a *pilot*: `sofiGetHoldings` reads
`/wealth/backend/v1/json/accounts` and keys holdings by
`account["apexAccountId"]`, while the trade path reads
`/wealth/backend/api/v1/user/funded-brokerage-accounts` and places against
`account["accountId"]`. Two endpoints, two field names. Whether they carry the
same string cannot be determined from the code, and a live read is out of scope
here. If they differ, dispatch ids and ledger ids diverge and the sweep — the
whole point of this migration — reconciles against the wrong keys. That question
must be answered by a live holdings-plus-accounts read before SoFi migrates, and
it should not be answered while also establishing the pattern.

SoFi's 3-account figure is also reported rather than verified: it has no
`rsa_positions` rows at all.

### Webull

A nested inline loop, profile × account, with the order body built per iteration
by `_build_order`. Step 2 is nominally already done —
`get_webull_session` stores a flat `account_ids` list — but the flat list is
lossy in exactly the way that matters. Each account belongs to a profile that
owns its own token and signing key pair; the flat list drops that binding, so a
scoped `webullTrade` must reverse-map `account_id` → entry via
`_session_profiles` to recover `entry["token"]` and `entry["profile"]`. And
identical account ids across logins are a known collision, which is why
`_holdings_key` emits `profile:account_id` whenever there is more than one
profile — meaning the flat `account_ids` list and the holdings key are in
different formats for exactly the configuration where it matters. Qualifying the
session list the same way is the honest fix, and it is a change, not a no-op.

Account count is undetermined: no ledger rows, and Webull's one-approved-holder-
per-key-pair model means the count depends on how many profiles are configured.

## Ranking

This ordering is **not** a strict lexicographic sort of the brief's (a)→(b)→(c)→(d),
and it departs in two places. At the top it applies the fifth criterion argued in
the Pilot section below, which swaps ranks 1 and 2. In the tail it treats an
**undetermined** (a) as a deferral rather than a failure — Tradier and Webull
outrank TastyTrade and Firstrade here on migration cost, where strict (a)-first
would sink all three undetermined brokers below both confirmed ones. One holdings
read could move any of them, which is why they are ranked on what is knowable
now.

1. **Public** — pilot. (a) confirmed, (c) done, one namespace, step 1 cost Low.
   Fails (b) as stated: no helper, though the loop body is a near-mechanical
   hoist — it moves intact, but its bookkeeping has to become return values.
2. **Robinhood** — (a) confirmed, (b) satisfied but degraded, one namespace;
   costs a session shape change. **Ranks first under the brief's literal
   criteria** — see Pilot.
3. **SoFi** — best helper, real planned play, but (c) missing, auth is lazy by
   design, and the apexAccountId/accountId namespace question is open.
4. **Tradier** — (c) done and step 1 is low, but (a) is undetermined.
5. **TastyTrade** — (a) confirmed and namespace clean, but the SDK-object session
   makes step 2 expensive.
6. **Webull** — (c) nominally done, but (a) undetermined and the flat list loses
   the profile binding.
7. **Schwab** — (a) undetermined, (c) false despite the docstring, and two
   identifiers in play.
8. **Firstrade** — (a) confirmed, but the compound sub-$1 order body breaks the
   one-leg-one-order contract the pilot is supposed to establish.

## Pilot

**Chosen:** Public

**This departs from the brief's stated ranking order, deliberately.** Read
strictly, the brief's (a)→(b)→(c)→(d) lexicographic order names **Robinhood**,
not Public: both have (a), Robinhood has (b) and Public does not, and (b)
outranks (c). This survey adds a fifth criterion the brief did not list —
**identifier-namespace consistency**, that the session, the trade path and the
holdings key use one id — because the code makes it load-bearing in a way the
brief could not have known before the loop bodies were read: the dispatch id, the
`rsa_positions` row and the sweep's holdings lookup are the same string or the
sweep reconciles against the wrong key. That corrupts the first of the four costs
ADR 0007 lists — "the ledger has to guess" (line 24) — and leaves the other three
untouched; it is one cost of four, not the whole reason the migration exists.
Public satisfies it and two of the eight demonstrably do not. The
second reason is that Robinhood's (b) is degraded rather than clean:
`_submit_order_for_account` takes the whole account dict, not an id, and the
dicts come from a fresh API call rather than the session, so scoping it still
means a lookup and a not-found branch — not the free win a satisfied (b) implies.

**A reader who rejects the fifth criterion should pick Robinhood.** That is the
honest fallback, and none of the per-broker findings change if it is taken:
Robinhood's step 1 stays low, its step 2 stays a session shape change, and its
namespace is clean anyway. The choice is a judgment about which constraint binds
hardest, not a forced conclusion.

**Why:** Public is the only broker of the eight that satisfies (a), (c) and the
fifth criterion at once — three accounts confirmed in `rsa_positions`
(`ACCT0001`, `ACCT0002`, `ACCT0003`), `get_public_session` already caches real
`account_ids`, and a single identifier (`accountId`) is used by the session, by
the trade URL `/trading/{account_id}/order`, and as the key of the holdings dict,
so dispatch ids, ledger rows and sweep reconciliation cannot drift apart. Its
loop body is inlined but self-contained — a uuid `orderId`, a payload, one POST
and one 401-refresh-and-retry — so step 1 is a near-mechanical hoist into a
`_public_submit_order(...)` that mirrors `_fennel_submit_order`: the body moves
intact, and what changes is its bookkeeping, since the two `continue`s become
`return False` and the success and failure counters become return values. Step 2
is already done, leaving only the registry flip to prove. Criterion (d), cheap
live proof, does not separate the top two: `rsa_positions` holds 27 rows for
Public and 27 for Robinhood, so either would be exercised by the next real RSA
buy without waiting for a broker-specific play. The choice rests on (c) plus
identifier-namespace consistency.

**Rejected alternatives:**

- **Robinhood** — the brief's literal criteria rank it first; clean namespace and
  a helper, though a degraded one that takes the account dict rather than an id.
  Set behind Public because the session is the bool `True`, so step 2 is a shape
  change the pilot would be inventing rather than demonstrating.
- **SoFi** — the only true `account_id`-taking helper, but holdings key by
  `apexAccountId` while orders place against `accountId`, and that has to be
  settled by a live read before it can be trusted.
- **Tradier** — step 1 and 2 are both cheap, but nothing establishes that this
  login has more than one account, and criterion (a) is the gate.
- **TastyTrade** — three confirmed accounts, but populating `account_ids` means
  wrapping the SDK `Session` object and touching every call site in the module.
- **Webull** — session `account_ids` exist but are flat across profiles, losing
  the token binding and disagreeing with the `profile:account_id` holdings key.
- **Schwab** — the docstring's claim that it populates `account_ids` is false,
  and `hashValue` (to place) versus `accountNumber` (to key) is a second
  identifier problem on top.
- **Firstrade** — three confirmed accounts, but on sub-$1 tickers each iteration
  places a buy and a compensating sell, so one leg is two orders and the
  migration's core accounting claim would not hold at RSA prices.

## Follow-ups this survey opens

- Fix the `session_manager_accounts` docstring (`src/execution/in_process.py`) and
  the Evidence section of `specs/account-scoped-brokers.md`: Robinhood and Schwab
  do not populate `account_ids`; Tradier and Public do.
- Before SoFi migrates, confirm whether `funded-brokerage-accounts.accountId` and
  `json/accounts.apexAccountId` are the same string.
- Decide, before Firstrade migrates, what the sub-$1 excess-share sell is in a
  per-account world.
- Account counts for Tradier, Schwab and Webull are unknown from the code and
  from the ledger. They need a holdings read before either is scheduled.
