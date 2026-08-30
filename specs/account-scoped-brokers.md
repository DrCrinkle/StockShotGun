# Spec: Account-scoped broker dispatch

> Decision and rationale: `docs/adr/0007-account-scoped-broker-dispatch.md`.
> This spec is the *how*: the per-broker contract, the `--account` selector, the
> rollout order, and what counts as proof.

## Problem

Thirteen of fourteen brokers take no `account_id`, so a broker with three accounts
behind one login receives a single leg and fans out internally. The engine records
one `rsa_positions` row under the placeholder id `"primary"` while three accounts
hold shares, and `run_sweep` only ever sells what the ledger lists.

`_expand_blind_account_legs` papers over this by reading holdings back after the
buy. Its own docstring names the first hole (a pre-existing position is
indistinguishable from one this order filled); 2026-08-30 found the second, when a
KAPA buy on SoFi had to be deferred to the next session because a queued,
unfilled order reveals no accounts at all and would have recorded one position
instead of three.

## Evidence

AST survey of every `*Trade` function, 2026-08-30:

| Shape | Brokers | Migration cost |
|---|---|---|
| Loops over accounts internally | Robinhood, Tradier, TastyTrade, Public, Firstrade, Schwab, SoFi, Webull | Hoist the loop body into the signature |
| Delegates to a client class | Wells Fargo, Chase, Fidelity | Unknown until read |
| Shared factory | BBAE, DSPAC (Redbridge) | Unknown until read |
| Already account-scoped | Fennel | Done |

Brokers observed holding three accounts each, from `rsa_positions` for trade 7 and
a live SoFi holdings read: Chase, Fennel, Public, Robinhood, TastyTrade, Wells
Fargo, SoFi.

BBAE and DSPAC each show a single distinct `rsa_positions.account_id`, and that id
is the literal string `"primary"` — the blind-dispatch placeholder. That is
evidence of account-blindness, not a count of one account. Their real account
counts are unknown.

Brokers whose session already populates `account_ids`, verified against each
session initializer on 2026-08-30: **Fennel, Tradier, Public, Webull**. Robinhood
and Schwab do **not** — `sessions["robinhood"]` is the bool `True` and
`sessions["schwab"]` is the schwab-py client object, so both fail
`session_manager_accounts`' `isinstance(session, dict)` guard and fall through to
`["primary"]` silently. The `session_manager_accounts` docstring still claims
Fennel, Robinhood, Schwab and Webull; it is stale and should not be re-trusted.
Loop-body survey: `docs/superpowers/notes/2026-08-30-loop-body-survey.md`.

Account counts for **Tradier, Schwab and Webull** are undetermined: their loops
support N accounts, but neither the code nor `rsa_positions` says whether these
logins hold more than one. Having more than one account behind a login is the
gate for migrating at all, so each needs a holdings read before it is scheduled.

### Open questions this evidence raises

- **Firstrade places two live orders per account, today.** When
  `symbol_data.last < 1.00` — the price regime this system trades in —
  `firstradeTrade` inflates a buy to `max(qty, 100)` (`brokers/firstrade.py:40`,
  and again at `:144` in `firstradeValidate`) and, on success, immediately places
  a second order selling the excess `adjusted_qty - qty` back. One leg, two live
  orders. That is an existing per-leg accounting failure of exactly the kind this
  change exists to remove, and it is not fixed by adding an `account_id` kwarg:
  a scoped `firstradeTrade` would still return one leg result for two orders.
  Migrating Firstrade requires first deciding what the excess-share sell is in a
  per-account world — its own leg, or a suppressed side effect.
- **Schwab has two identifiers.** It places with `account["hashValue"]` but keys
  holdings by `accountNumber`, so the id the ledger carries is not the id
  `place_order` takes. A scoped `schwabTrade` needs a per-call
  accountNumber → hashValue resolution, and a decision about which is canonical.
- **Webull's flat `account_ids` loses the profile binding.** Each account belongs
  to a profile owning its own token and key pair, and `_holdings_key` emits
  `profile:account_id` whenever there is more than one profile — so the session
  list and the holdings key are in different formats in exactly the multi-profile
  case where ids collide.
- **SoFi's trade and holdings ids come from different endpoints.** Orders place
  against `accountId` from `/v1/user/funded-brokerage-accounts`; holdings are
  keyed by `apexAccountId` from `/v1/json/accounts`. Whether those are the same
  string cannot be determined from the code. If they diverge, dispatch ids and
  ledger ids disagree and the sweep reconciles against the wrong keys, so this
  needs a live read before SoFi migrates.

## Decision

### The per-broker contract

```python
async def sofiTrade(side, qty, ticker, price, account_id=None):
    # account_id given   -> place exactly ONE order for that account,
    #                       return that single call's result
    # account_id is None -> existing blind loop, unchanged
```

The `None` default is load-bearing. Adding the parameter changes no behavior,
because nothing calls it that way until the broker's flags flip. Each broker
therefore migrates in three independently shippable steps:

| Step | Change | Runtime effect |
|---|---|---|
| 1 | Add `account_id=None` and the single-order branch | none |
| 2 | Session initializer populates real `account_ids` | none |
| 3 | Flip `multi_account` + `account_scoped_trade` together | **the switch** |

Step 3 is one line in a registry spec, which is also how it is reverted.

### The `--account` selector

Repeatable and broker-qualified:

```
./stockshotgun buy 1 KAPA --broker SoFi                       # every SoFi account
./stockshotgun buy 1 KAPA --account SoFi:ACCT1001             # one account, broker implied
./stockshotgun buy 1 KAPA --account SoFi:ACCT1001 --account Fennel:acct0001
```

Bare account ids are rejected as ambiguous: Webull already keys holdings
`profile:account_id` precisely because identical ids collide across logins.
Qualifying by broker avoids inventing a resolution rule, and `--account` implying
`--broker` keeps the common case to one flag.

**Omitted means every account at every selected broker** — the required default,
and identical to today's behavior, so the default path never changes mid-migration.

**`--account` implies `--broker`, and that implication lives at the CLI.** With
`--broker` absent, the order's broker set is exactly the brokers named in
`--account`; naming one account must not leave the other thirteen brokers at
full fan-out. With both flags given, an `--account` naming a broker outside
`--broker` is an error, not a silent union or a silent drop — widening or
narrowing an operator's stated target set is not the CLI's call.

The engine's `filter_accounts_by_selection` keeps the complementary contract:
a broker the selection does not mention keeps ALL of its accounts. That is
deliberate, and the two rules only look contradictory out of context — the
engine helper is handed a broker set that the caller has already resolved, so
"unmentioned" there means "the caller wants this broker whole", not "the
operator forgot to name it". The implication belongs where `--broker` is
resolved, which is the CLI; the MCP router exposes no account selector at all.

Naming an account on a broker that is still blind must fail at **pre-flight**,
naming which brokers cannot target accounts yet. Today it fails per-leg with
`account_scoped_dispatch_unsupported`, after a proposal has already been minted.

### Guards

1. **Static, in the suite**: no `BrokerSpec` may set `multi_account=True` while
   `account_scoped_trade` is `False`.
2. **At account discovery**: a spec with `multi_account=True` whose session
   yields no real `account_ids` raises, instead of `session_manager_accounts`
   quietly returning `["primary"]` at order time. The engine turns that raise
   into a **per-broker skip**, reported in `propose_order`'s `skipped_brokers`
   with reason `account_discovery_failed`, and the other brokers' legs proceed
   untouched. It is not a whole-order abort: several session initializers
   swallow an auth failure into `sessions[key] = None`, so one broker's expired
   token would otherwise take the whole fan-out down mid-buy-window. If NO
   broker survives discovery, the order fails with a non-zero exit rather than
   rendering an empty fan-out as success.
3. **In the ledger**: a migrated broker may never write a `"primary"` position row.

## Rollout

1. **Infrastructure, no broker migrated.** `--account`, the pre-flight guard, and
   guards 1 and 2. Fully unit-testable; nothing changes at execution time.
2. **Read the eight loop bodies** and choose the pilot. Done 2026-08-30 — the
   pilot is **Public**. Tradier and Public skip step 2; Robinhood and Schwab do
   not, contrary to the docstring (see Evidence). SoFi does not either, but
   already threads a real `account_id` into `_sofi_place_order`.
3. **Pilot broker, all three steps**, establishing the pattern.
4. **Remaining brokers**, one per commit, in ascending order of unknown.
5. **Delete** `_expand_blind_account_legs` and `BLIND_ACCOUNT_IDS` once no blind
   multi-account broker remains.

## Testing

Steps 1 and 2 are ordinary unit tests. Step 3 cannot be proved by a test, because
no test places an order. Its proof is:

1. `--dry-run` — a full-pipeline rehearsal. Expect N legs carrying real account
   ids, not one leg marked `primary`.
2. The next real RSA buy at that broker.
3. **Acceptance**: `rsa_positions` for that trade holds N rows with real account
   ids and no `"primary"`.

That third assertion is the acceptance test for every broker in turn, and the only
one that distinguishes a working migration from a plausible-looking one.

## Out of scope

- **Per-account quantity.** The selector chooses accounts; it does not size them.
- **Single-account brokers.** They may stay blind; the decision is made per broker
  when it is read.
