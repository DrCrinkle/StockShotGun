# RSA Agent Workflow

> How an MCP-aware agent drives StockShotGun's reverse-split arbitrage loop end-to-end. This doc names the decision/code boundary, the sell-trigger heuristic, broker settlement window semantics, partial-failure semantics, the persistence contract, and the loop termination conditions. Where the code does not enforce what a gate's name suggests, it says so.

## The loop

```
                        ┌──────────────────────────┐
                        │   buy decision (agent)   │
                        │  (ticker + ratio + ETA)  │
                        └────────────┬─────────────┘
                                     │
                          ┌──────────▼──────────┐
                          │  propose_order      │
                          │  (router MCP, gate) │
                          └──────────┬──────────┘
                                     │ proposal_id
                          ┌──────────▼──────────┐
                          │  PRINCIPAL APPROVAL │  ← humans gate live orders
                          └──────────┬──────────┘
                                     │ approved
                          ┌──────────▼──────────┐
                          │  execute_order      │
                          │  (per-leg tokens)   │
                          └──────────┬──────────┘
                                     │ execution dict
                          ┌──────────▼──────────┐
                          │  record_rsa_trade   │  ← writes rsa_trades +
                          │  (agent calls it)   │    rsa_positions rows
                          └──────────┬──────────┘
                                     │
                          ┌──────────▼──────────┐
                          │  WAIT (split date)  │
                          └──────────┬──────────┘
                                     │
                ┌────────────────────▼────────────────────┐
                │  run_sweep(trade_id) (daily)            │
                │  classifies each position per broker    │
                └────────────────────┬────────────────────┘
                                     │
                ┌────────────────────▼────────────────────┐
                │  agent reviews classifications          │
                │  ARRIVED → check value, date and proof  │
                │  AMBIGUOUS legs → wait or escalate      │
                │  AWAITING_SPLIT → wait                  │
                │  ERROR → surface to principal           │
                └────────────────────┬────────────────────┘
                                     │ verified, priced candidates
                          ┌──────────▼──────────┐
                          │  sell_arrived       │
                          │  (proposes sells)   │
                          │  + principal gate   │
                          └──────────┬──────────┘
                                     │
                          ┌──────────▼──────────┐
                          │  execute_order sell │
                          └─────────────────────┘
```

## The decision/code boundary

| The agent decides | The code enforces |
|-------------------|-------------------|
| Which RSA opportunity to enter (ticker, ratio, ETA) | Checks priced proposals against order and daily dollar limits (ISC-13/14) |
| Which brokers to fan out across | Per-symbol freeze list (ISC-42) |
| When to sweep (cadence — daily by default) | Intent-binding hash on every proposal (ISC-39) |
| When a sweep result is "ready enough" to propose a sell | Per-leg single-use tokens (ISC-11/12/40) |
| Whether to escalate AMBIGUOUS classifications early | Circuit breaker on consecutive broker errors (ISC-43) |
| Whether to stop early and escalate | Tamper-evident order audit history |
| Whether to retry a partial-failure broker | A leg addressed to a real account on an account-blind broker fails (`account_scoped_dispatch_unsupported`) |

The router rejects unknown proposals (`proposal_not_found`) and mode changes (`dry_run_mismatch`). Individual leg checks reject altered intent or reused confirmations. A refused proposal does not authorize a placement.

Use a finite, positive limit price for live proposals. A rehearsal is not proof of available cash, day-trade eligibility, reconciled holdings or a fill. Surface exclusions and stop on missing evidence rather than changing the order to get past a refusal. A sell limit is a minimum acceptable price, not a cap on actual proceeds.

## The sell-trigger heuristic

**`share_arrived` is a candidate, not permission to sell.** Review each broker and account separately. Match the trade and position to the dated buy fills, confirm the split's effective date, then use a fresh holdings observation and a timestamped quote for the same post-split security. Record the quote source, currency and time alongside the sweep date. Never infer settlement from the date alone.

Compare the shares actually delivered with the original investment, not with a projected round-up:

- **Post-split value** = `observed_qty × current price` for the verified lot. `expected_post_qty` is a rounded-up estimate, not the realized share count.
- **Pre-split cost basis** = sum of confirmed pre-split fill quantities × their respective fill prices, plus attributable acquisition costs. Compare like currencies. Show value minus basis and account separately for known selling or reorganization fees. An unfilled limit is not proceeds; only confirmed sale fills establish realized profit or loss.
- If the date, basis, current price, sellable shares or attribution to this lot is missing or stale, report **unknown** and hold. Do not substitute zero, a proposed price, a broker-wide total or another account's basis. Show losses and unresolved fees to the principal. The router does not make an economic decision or supply the missing evidence.

**Example.** A confirmed 2026-05-08 buy of 100 shares at $0.30 cost $30 before fees. A 1:25 split takes effect 2026-05-11. On 2026-05-14, Fennel reports four delivered shares and a verified 14:00 UTC quote is $8.50. The gross value is $34, or $4 above pre-split cost basis before fees. Show the comparison for approval, not as a $4 realized gain. If a sibling account still shows 100 shares, do not value them at the post-split price.

### Processing windows and classifications

Use the returned `processing_window_days` for each position. `BROKER_PROFILES` in `src/rsa_domain/sweep.py` uses **calendar days** from `expected_split_date`, not from purchase or first sweep:

| Days | Broker |
|---:|---|
| 5 | Schwab |
| 10 | Chase, WellsFargo |
| 15 | Robinhood, TastyTrade |
| 20 | Fennel, Tradier, Fidelity and the fallback for unknown profiles |
| 25 | BBAE, Firstrade, Public, SoFi, Webull |

`run_sweep` returns both `initial_status` and `resolved_status`. The window resolves **only** `ambiguous`; another status does not become an arrival just because the window elapsed.

1. **`share_arrived`** — check the evidence and economics above, even within the window. A reduced quantity can qualify below the expected count. Reconcile any shortfall before proposing.
2. **`ambiguous`** — observed, pre-split and expected quantities coincide, as with a single share rounded back to one. Wait through the last day. Only `today > expected_split_date + processing_window_days` changes the classification to `share_arrived`. For the Fennel example, an ambiguous holding stays ambiguous through 2026-05-31 and changes on 2026-06-01. Without a date it stays ambiguous. A date-based change still needs broker confirmation.
3. **`awaiting_split`** — unchanged quantity differs from the expected count. Wait.
4. **`fractional_pending`** — less than one share is visible. Check for actual delivery or cash in lieu; a round-up is not guaranteed.
5. **`processing`** — zero, missing or otherwise unresolved quantity. Wait. Escalate unresolved positions after their respective windows, not as completed sales.
6. **`skipped`** — no session, an already sold position or a superseded observation. No new observation is recorded.
7. **`error`** — report the failed broker read. Do not overwrite its last good observation.

Each result also carries `symbol`: where the shares were seen, the ticker or its temporary `{ticker}D` symbol (a broker that shows nothing under the ticker is read a second time under `{ticker}D`).

### What `sell_arrived` proposes

`sell_arrived(trade_id, price=<positive limit>)` re-sweeps and proposes sells grouped by quantity. It never executes. Each successful entry in `proposals` has its own `proposal_id`. One price applies to every group. Check the fresh legs against the reviewed lots; if a group includes an unverified account, do not execute that group. Check individual refusals even if the overall response says `ok`.

- **Account-scoped brokers** (Robinhood, Fennel, TastyTrade): each eligible account gets a leg for its observed quantity. Only TastyTrade also supports the required fill lookup. Live planning reconciles tracked broker orders before admission; `PYTHONPATH=src .venv/bin/python -m agentic.cli sync-fills` refreshes them without another proposal.
- **Account-blind brokers**: the production engine excludes these destinations from live proposals until fan-out is bounded. For planning and fixtures, the planner groups the broker into one blind leg only when all its positions have arrived and every reported account, including empty destinations, shows the same positive quantity. That quantity applies **per account**, not to the broker total. A holdings map cannot establish the existence or size of an omitted account. Hold if the actual destinations cannot be verified.
- **`not_proposed`** appears in the result only when non-empty; each entry names the broker, account, symbol, `observed_qty` and a `reason`:
  - `held_under_temporary_symbol` — the shares sit under `{ticker}D`. Selling as `{ticker}D` would slip past a freeze on `{ticker}`, so it is the operator's call.
  - `blind_broker_positions_not_all_arrived` — a blind broker with some positions not yet arrived.
  - `blind_broker_accounts_hold_different_quantities` — a blind broker whose accounts hold different quantities.
  - `blind_position_at_account_scoped_broker` — a blind-placeholder position recorded at an account-scoped broker, so no account is named to sell from.

## Per-broker failure semantics during sweep

`run_sweep` reads brokers concurrently and shares each broker's result across its positions. A failed primary read gives that broker's positions `resolved_status: error` with an `error` message and a count in `summary`. Sibling brokers still return useful results. A failed temporary-symbol lookup after a successful empty primary read keeps the primary result. Neither an empty result nor an absent account proves a sale. Escalate the uncertainty; review unaffected positions separately.

## Persistence contract

The router uses `RsaService` and `RsaStore` in `src/rsa_domain/service.py` and `src/rsa_domain/ledger.py`. The ledger lives in one SQLite file, `logs/automation.sqlite3` under the project root by default, or the absolute `SSG_DB_PATH`. Use the tools, not direct table writes.

**Record a buy.** After a live router buy, pass the exact `execute_order` result to `record_rsa_trade`, with the ticker, split ratio and known ISO effective date. The CLI/TUI submission flow records eligible buys through the same service. Only `ok: true` legs enter the ledger. A mismatched ticker, sell, rehearsal (including a dry-run success leg), no successful legs, nonpositive or fractional quantity, invalid ratio or invalid supplied date is refused. A placement receipt is not fill evidence.

| Table | What persists |
|---|---|
| `rsa_trades` | Trade ID, ticker, split terms, optional signal link, creation time and notes. Creation time is not the buy fill date. |
| `rsa_positions` | One row per trade, broker and account after expansion. `pre_split_qty` is the leg's own `qty` when the execution carries one, else the order quantity; it is not the broker's total or a verified fill. |
| `rsa_execution_legs` | Original dispatch identity: `(broker, account_id, execution_key)` links the leg's `idempotency_key` to the trade **before** any account expansion. |
| `sweep_state` | Latest accepted status and quantities, first and last check times, and any recorded `sold_at`. |
| `sweep_history` | One append per accepted persisted observation, including its time and details. |
| `rsa_position_sales` | A disposition recorded before there was a `sweep_state` row. |

**Blind buys.** If the holdings read shows at least two real accounts holding the symbol, the service expands a blind buy into a position for each. Otherwise, including an unreadable snapshot, it keeps one blind position. Check `account_expansion` notes when present. Pre-existing holdings can look like purchases; do not attribute them to this trade without proof.

**Replay.** The service checks for duplicates under a SQLite writer lock and commits the trade, positions and any keys together. Any previously recorded original leg key refuses the whole replay with the existing `trade_id`, even after sale or a changed holdings snapshot. Distinct fully keyed executions may create identical open positions. For an older trade without keys, the service also compares open positions by ticker, normalized ratio and the set of broker, account and quantity tuples, ignoring expanded account IDs for incoming blind brokers. An incoming execution without a distinct key for every successful leg uses that fallback against all open trades and stores no partial key set. Inspect the returned trade on a duplicate; never place a second order to retry a ledger write.

**Observations and sales.** `get_rsa_trade` returns the trade and positions with the latest `sweep_status`, quantities, `last_checked` and combined `sold_at`, not the key set, full history, fill prices or a quote. `run_sweep` defaults to `dry_run=True` and `sell_arrived` uses an internal dry sweep: neither persists observations. With `dry_run=False`, each accepted position updates state and appends history in one transaction; see `persisted_position_ids`. Failed, skipped, older and already sold observations do not overwrite state. Proposal-only sweeps also check for a newer observation or sale after the read.

`RsaStore.mark_sold` preserves the first disposition time. A recorded sale excludes the position from subsequent planning; the trade stays open while any position lacks `sold_at`. The router does not call `mark_sold` on order acceptance. Reconcile confirmed fills and outstanding orders separately before any retry. A missing `sold_at` is not proof the shares remain available.

## Termination conditions

One loop follows a single `trade_id` from its first router sweep. The first limit reached stops further sweeps and sell proposals until the principal reviews the trade and explicitly authorizes a fresh loop. Neither a restart nor midnight grants a fresh budget. `RsaService.loop_step` checks the `rsa_loops` row under a SQLite writer lock. Each RPC consumes a cycle, including a dry sweep; dry mode never persists holdings. A stopped loop returns `loop_limit`. Only the interactive local `agentic.cli reset-loop` review starts a new generation and records the reason in `rsa_loop_reviews`. Plans reserve the whole estimated amount before minting, so failed or expired offers do not automatically restore loop headroom. Do not run an unattended loop.

| Limit | How to count |
|---|---|
| **30 cycles** | Count each `run_sweep` or `sell_arrived` attempt once, including dry sweeps and failed reads. The sweep inside `sell_arrived` is that call's cycle, not another one. No 31st attempt. |
| **720 hours** | Stop at 30 elapsed days from the first cycle, including idle time, independent of the split date and broker window. Recheck after slow reads and before proposing. |
| **Total spend** | Cap cumulative sell notional at `SSG_MAX_DAILY_USD` (default $2,000) for the **whole loop**, without daily replenishment. Before proposing, sum positive limit price × quantity per destination across all groups and brokers, including each blind destination. Stop if the next batch would exceed the remaining amount, or if no headroom remains. Do not count execution of an already budgeted proposal a second time. |

If the prior usage, price or fan-out cannot be established, stop rather than assume unused budget. A proposal estimates notional, not cash paid, fees or sale proceeds. Do not bypass a stop with a fresh proposal or an alternate order tool. A declined or missing approval also stops execution. Escalate breaker refusals and uncertain outcomes. Finish only when each position's disposition is confirmed.

## The two-step gate (non-negotiable)

Every order — buy AND sell, every iteration of the loop — goes through the two-step propose/execute flow:

1. **Propose** — rehearse with `dry_run=True`. Request a separate priced live plan via `propose_order` or `sell_arrived`. The gate checks the intent and issues expiring per-leg confirmations for accepted proposals.
2. **Principal confirmation** — show each `proposal_id`, price, quantities, destinations, estimate, exclusions and evidence. Obtain explicit approval for that exact plan. A proposal ID is not proof of human consent.
3. **Execute** — call `execute_order` with the approved `proposal_id` and explicit `dry_run=False` (the agent CLI uses `--live`). Each leg validates its own single-use confirmation. Inspect all outcomes: a successful placement is not a fill, and a failed or timed-out leg is not necessarily proof of non-placement. Reconcile uncertain results before any further action.

**There is no single-call live order path.** `place_order` with `dry_run=False` and no `proposal_id` is explicitly rejected (ISC-18).

## What's not in this doc

- **How to choose which RSA opportunities to enter** — that's the agent's edge, not the infrastructure's. The router gives you the primitives; the agent provides the signal.
- **Tax accounting** — out of scope. Use a downstream tool (or the audit log) to reconstruct cost basis.
- **Cross-trade coordination** — each RSA trade is independent. Multiple agents driving multiple trades simultaneously are supported by the per-leg-token design but not orchestrated here.

## Tools

The router (`src/agentic/router/_server.py`) exposes 16 tools. The RSA and signal ones are `src/agentic/router/rsa_tools.py` over `RsaService` (`src/rsa_domain/service.py`); the order ones are the `ExecutionEngine`.

- **Orders:** `list_brokers`, `get_holdings`, `propose_order`, `execute_order`, `place_order`
- **Ledger and sweep:** `record_rsa_trade`, `get_rsa_trade`, `run_sweep`, `sell_arrived`
- **Signals and recaps:** `scan_signals`, `promote_signal`, `dismiss_signal`, `recap_ingest`, `scan_split_filings`, `find_split_filings`, `dismiss_edgar_lead`
