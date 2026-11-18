# ADR 0007: Account-Scoped Broker Dispatch — The Engine Owns the Fan-Out

- **Status**: Proposed (2026-08-30)
- **Amends**: ADR 0004 (registry as single source — adds an invariant between two of its flags)
- **Relates**: ADR 0001 (per-account positions), ADR 0006 (execution engine as core)

## Context

Thirteen of the fourteen registry specs describe an **account-blind** broker: the
trade function takes no `account_id`.

```python
async def sofiTrade(side, qty, ticker, price)               # account-blind
async def fennelTrade(side, qty, ticker, price, account_id) # account-scoped
```

An account-blind function cannot be aimed. Handed "buy 1 KAPA", it decides
internally which accounts to hit — `sofiTrade` loops over every funded account and
places one order in each. The engine dispatches a single leg and the broker fans
out somewhere the engine cannot observe.

That invisibility costs four things.

**The ledger has to guess.** `record_rsa_trade` writes one `rsa_positions` row per
executed leg, so a blind broker yields one row under the placeholder account id
`"primary"` while three accounts actually hold shares. `run_sweep` iterates ledger
positions, so the other two are never swept and their shares are never sold — and
because `_coerce_qty` returns the first matching account's quantity, the sweep
reports a healthy match rather than a discrepancy. `_expand_blind_account_legs`
compensates by reading holdings back after the buy, but that inference has two
documented holes: an account that already held the ticker is indistinguishable
from one this order filled, and an order that has not filled yet reveals nothing
at all.

The second hole is not hypothetical. On 2026-08-30 a KAPA buy on SoFi (three
accounts) had to be deferred to the next market session specifically because
submitting it while the market was closed would have left the order queued, the
read-back empty, and two of three shares unsweepable.

**No per-account control.** There is no way to skip an account, or to retry the
one account whose order failed.

**No failure isolation.** Three real orders collapse into one leg result, so a
partial failure inside a broker module is invisible to the engine.

**Under-counted enforcement and audit.** Gates and the audit log see one leg where
three orders were placed.

### Why this is smaller than it looks

Fennel already migrated, and its signature is backward compatible:

```python
async def fennelTrade(side, qty, ticker, price, account_id=None):
    # given  -> place exactly ONE order for that account
    # None   -> legacy blind fan-out over every cached account_id
```

An AST survey of every trade function (2026-08-30) found eight brokers that
already loop over accounts internally, and therefore already resolve real account
ids and already issue one order per account: Robinhood, Tradier, TastyTrade,
Public, Firstrade, Schwab, SoFi, Webull. For those, the per-account call exists;
it is merely wrapped in a loop the engine cannot see. Wells Fargo, Chase and
Fidelity delegate to a client class, and BBAE/DSPAC share the Redbridge factory.

## Decision

**Every broker with more than one account behind a single login takes
`account_id` and places exactly one order per call. The engine owns the fan-out.**

1. Trade functions gain `account_id=None`. When given, place one order and return
   that call's result. When `None`, keep the existing blind loop.
2. Session initializers populate real `session["account_ids"]`.
3. `multi_account` and `account_scoped_trade` flip together, per broker, in one
   commit.

**Omitting an account means every account at that broker.** This is both the
required behavior and what already happens today, so the default path is
unchanged at every point during the migration.

### The invariant this adds to ADR 0004

`multi_account=True` with `account_scoped_trade=False` multiplies orders: the
engine sends N legs and each still fans out internally, so N accounts become N²
live orders. ADR 0004 left this as a prose warning on `BrokerSpec`. It becomes a
test.

A second, subtler dependency is not expressible in either flag.
`session_manager_accounts` reads `session["account_ids"]` and **silently falls
back to `["primary"]`** when the field is missing or empty. A broker whose flags
flip before its session populates real ids therefore produces one leg addressed to
`"primary"`, which the dispatch guard rejects as
`account_scoped_dispatch_unsupported` — a message that reads as a broker problem
rather than a migration problem. That gets a session-init assertion.

## Migration

Incremental, per broker, each step shipping green. Only step 3 changes runtime
behavior, and reverting it is a one-line edit to a registry spec rather than a
code revert. Full sequencing, the `--account` selector, and the acceptance test
live in `specs/account-scoped-brokers.md`.

## Consequences

- The RSA ledger records what actually happened rather than reconstructing it.
- `_expand_blind_account_legs` already leaves legs carrying real account ids
  untouched, so it narrows as brokers migrate and is deleted, with
  `BLIND_ACCOUNT_IDS`, once the set is empty. It does not need a cleanup pass.
- Per-leg tokens, `ok`/`reason`, and audit rows become one-per-account.
- Order count at a migrated broker is unchanged: N accounts still receive N
  orders. Only who iterates changes.

## Reversibility

Per broker, flip both flags back to `False`. The `account_id=None` branch is
retained precisely so that revert needs no code change. The migration is
abandonable at any broker boundary, leaving a mixed tree that is correct because
each broker's dispatch is decided by its own spec.

## Open questions

- **Which broker pilots this — answered: Public.** The eight loop bodies were
  read on 2026-08-30 (`docs/superpowers/notes/2026-08-30-loop-body-survey.md`).
  This bullet previously said Robinhood, Schwab and Webull already populate
  `account_ids`, which removes step 2 for them. That was taken from the
  `session_manager_accounts` docstring and is false. Verified against the session
  initializers: **Tradier and Public** populate `account_ids`; **Robinhood and
  Schwab do not** — `sessions["robinhood"]` is the bool `True`
  (`brokers/robinhood.py:283`) and `sessions["schwab"]` is the schwab-py client
  object (`brokers/schwab.py:253`), and both are silently rejected by
  `session_manager_accounts`' `isinstance(session, dict)` guard, falling through
  to `["primary"]`. Public is the pilot because it is the only broker of the
  eight with three accounts confirmed in `rsa_positions`, `account_ids` already
  populated, and a single identifier (`accountId`) shared by the session, the
  trade URL and the holdings key — so step 2 is done and only the registry flip
  remains to prove. That last property is a fifth criterion the survey's own
  ranking list did not contain; read strictly, those stated criteria name
  Robinhood rather than Public. **A reader who rejects identifier-namespace
  consistency as a criterion should pilot Robinhood instead.** The survey notes
  cited above carry the full argument.
- **Single-account brokers.** Not every one of the thirteen has multiple accounts
  behind a login. Those that do not may stay blind indefinitely; the decision is
  per broker, made when it is read.
- **Client-class brokers.** Wells Fargo, Chase and Fidelity place through a client
  object rather than a loop, so their migration shape is unknown until read.
  Fidelity's spec already states that `multi_account=True` is its correct end
  state.
- **Per-account quantity is out of scope.** `--account` selects accounts; it does
  not size them differently. That is a separate change.

## Note on a stale comment

`execution/in_process.py` says "the other 12 registry specs remain account-blind."
That was written before Fidelity landed as the fourteenth broker. It is 13.

## Amendment (2026-11-18, untangle round 7): one flag

Step 3's two flags are now one, `BrokerSpec.account_scoped`. The invariant
above was tested in one direction only (`multi_account` without
`account_scoped_trade`); the reverse was declared legal, "the state a broker
occupies between migration steps". It was not safe. Account discovery read
`multi_account` and gave the broker one blind leg; `place_at_broker` read
`account_scoped_trade` and placed it; `automate` read `account_scoped_trade`
from the registry, found a blind leg at a scoped broker, and raised after the
order placed, recording nothing, so every later run bought again. No shipped
spec was in that state, but the suite pinned it as allowed.

With one flag neither half-state can be written down. Migrating a broker is
one commit: the trade fn's `account_id` keyword, its session's real
`account_ids`, and `account_scoped=True`, together. Two holds back it up:

- The engine never gives an account-scoped port a blind leg, whatever port
  discovered it: a scoped broker whose discovery returns only the blind
  placeholder (or nothing) sits the order out as a discovery skip, and one
  that returns it beside real ids gets only the real ids
  (`ExecutionEngine._discover_accounts`).
- Callers that reason about legs ask the engine (`ExecutionEngine.account_scoped`,
  the port's flag), never the registry, so they read legs the way they were made.

Step 1's "when `None`, keep the existing blind loop" still describes the trade
fns; the engine just never calls a scoped one without an account.
