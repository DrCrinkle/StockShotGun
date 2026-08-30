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

Brokers whose session already populates `account_ids`, per the
`session_manager_accounts` docstring: Fennel, Robinhood, Schwab, Webull.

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

Naming an account on a broker that is still blind must fail at **pre-flight**,
naming which brokers cannot target accounts yet. Today it fails per-leg with
`account_scoped_dispatch_unsupported`, after a proposal has already been minted.

### Guards

1. **Static, in the suite**: no `BrokerSpec` may set `multi_account=True` while
   `account_scoped_trade` is `False`.
2. **At session init**: a spec with `multi_account=True` whose session yields no
   real `account_ids` fails loudly, instead of `session_manager_accounts` quietly
   returning `["primary"]` at order time.
3. **In the ledger**: a migrated broker may never write a `"primary"` position row.

## Rollout

1. **Infrastructure, no broker migrated.** `--account`, the pre-flight guard, and
   guards 1 and 2. Fully unit-testable; nothing changes at execution time.
2. **Read the eight loop bodies** and choose the pilot. Robinhood, Schwab and
   Webull skip step 2; SoFi does not, but already threads a real `account_id` into
   `_place_order`.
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
