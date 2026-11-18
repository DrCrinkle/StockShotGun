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
                │  ARRIVED legs → sell_arrived            │
                │  AMBIGUOUS legs → wait or escalate      │
                │  AWAITING_SPLIT → wait                  │
                │  ERROR → surface to principal           │
                └────────────────────┬────────────────────┘
                                     │ ARRIVED present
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
| Which RSA opportunity to enter (ticker, ratio, ETA) | Dollar limits per order + per day (ISC-13/14), for orders that carry a price (see below) |
| Which brokers to fan out across | Per-symbol freeze list (ISC-42) |
| When to sweep (cadence — daily by default) | Intent-binding hash on every proposal (ISC-39) |
| When a sweep result is "ready enough" to propose a sell | Per-leg single-use tokens (ISC-11/12/40) |
| Whether to escalate AMBIGUOUS classifications early | Circuit breaker on consecutive broker errors (ISC-43) |
| When to terminate the loop (timing, drawdown, fatigue) | Tamper-evident audit log of every propose + execute (ISC-45) |
| Whether to retry a partial-failure broker | A leg addressed to a real account on an account-blind broker fails (`account_scoped_dispatch_unsupported`) |

**The agent never bypasses code.** If it tries to execute without a valid proposal_id, the router returns `rejected: true, reason: proposal_not_found`. If it tries to execute with a stale or tampered token, the broker leg returns `reason: intent_mismatch` or `reason: token_already_used`. If a priced order would breach a dollar limit, `propose_order` raises before any token is minted.

**What the gates do not cover today** (as the code stands; decisions for the operator, not behavior to work around):

- **Market orders are not dollar-capped.** An order with no `price` is estimated at a $0 reference price, so it adds nothing toward `SSG_MAX_ORDER_USD` or `SSG_MAX_DAILY_USD`. A priced (limit) order is estimated at `qty × price × legs`.
- **Reconciliation never fires.** The engine passes the gate no stored quantity and the account-status provider reports 0 observed shares, so the pre-buy reconciliation check has nothing to compare.
- **Settled-cash and PDT checks pass.** The production `PermissiveAccountStatusProvider` reports ample settled cash and no day trades, so those filters drop no account.

## The sell-trigger heuristic

For each per-broker, per-account `Position` in an RSA trade, `run_sweep` returns a `resolved_status`. The agent's sell-trigger rule:

1. **`share_arrived`** — sell. The broker's reported holdings have settled to the post-split quantity. This is the canonical "ready" signal.
2. **`ambiguous`** — wait OR escalate. Observed quantity equals both `pre_split_qty` and `expected_post_qty`, which means either (a) the split was 1:1, or (b) the broker hasn't updated holdings yet. `resolve_ambiguous_with_date` (`src/rsa_domain/sweep.py`) upgrades AMBIGUOUS → SHARE_ARRIVED when `today > expected_split_date + processing_window_days` for that broker's profile. If the per-broker window hasn't elapsed, the agent waits.
3. **`awaiting_split`** — wait. Observed quantity equals `pre_split_qty` but `pre_split_qty != expected_post_qty`. The split has not processed yet. No action.
4. **`fractional_pending`** — wait. The broker is mid-roundup for sub-share quantities. Most brokers settle these within 1-3 trading days.
5. **`processing`** — wait. Observed quantity is 0 or in flux. The broker is mid-settlement.
6. **`skipped`** — nothing was read: the broker has no session (not configured). Not written to the ledger.
7. **`error`** — surface to principal. The broker's holdings could not be read (login failed, rate-limit, SDK exception). Not written to the ledger.

Per-broker `processing_window_days` lives in `src/rsa_domain/sweep.py::BROKER_PROFILES`. Default for unknown brokers is 20 days.

Each result also carries `symbol`: where the shares were seen, the ticker or its temporary `{ticker}D` symbol (a broker that shows nothing under the ticker is read a second time under `{ticker}D`).

### What `sell_arrived` proposes

`sell_arrived(trade_id, price=None)` re-sweeps and proposes sells for the `share_arrived` positions, one proposal per distinct observed quantity. It never executes. Each leg's quantity is the observed post-split quantity.

- **Account-scoped brokers** (Robinhood, Fennel): each arrived position is sold in its own account, as its own leg.
- **Account-blind brokers** (the other eleven): the broker's trade function places the same order in every account on the login, so it gets ONE blind leg, and only when every position at that broker has arrived and every account that holds the ticker holds the same quantity. Otherwise the positions are listed under `not_proposed`.
- **`not_proposed`** appears in the result only when non-empty; each entry names the broker, account, symbol, `observed_qty` and a `reason`:
  - `held_under_temporary_symbol` — the shares sit under `{ticker}D`. Selling as `{ticker}D` would slip past a freeze on `{ticker}`, so it is the operator's call.
  - `blind_broker_positions_not_all_arrived` — a blind broker with some positions not yet arrived.
  - `blind_broker_accounts_hold_different_quantities` — a blind broker whose accounts hold different quantities.
  - `blind_position_at_account_scoped_broker` — a blind-placeholder position recorded at an account-scoped broker, so no account is named to sell from.

## Per-broker failure semantics during sweep

`run_sweep` reads each broker that has a position in the trade once, concurrently, through the engine's holdings reader. **Per-broker failures isolate.** One broker's auth-expired or SDK-explosion does NOT halt classification of the other brokers' positions. The failing broker's positions get `resolved_status: error` with the message in `error`; the summary count includes them under `error`. The agent decides whether to:

- proceed with the sells for the brokers that did report (typical)
- pause the whole loop and surface the failing broker to the principal (when a critical broker is down)

The router does not make this call — it surfaces structured per-broker results and lets the agent (or the principal) decide.

A holdings read that cannot see every account raises rather than returning a partial map, so a missing account is never read as 0 shares.

## Persistence contract

The agent reads RSA state through three tables, all in the SQLite store: `logs/automation.sqlite3` under the project root by default, or `SSG_DB_PATH` (absolute) when set (`settings.store_path()`).

| Table | Written by | What the agent reads |
|-------|------------|----------------------|
| `rsa_trades` | `RsaStore.record_trade`, called by `RsaService.record_trade` (the `record_rsa_trade` tool); the agent reads via `get_rsa_trade` | `ticker`, `split_ratio`, `expected_split_date`, `created_at` |
| `rsa_positions` | the same call, in the same transaction: one position per leg that placed, at the order's quantity (a blind leg is split into one position per account that holds the ticker); the agent reads via `get_rsa_trade` | `broker`, `account_id`, `pre_split_qty` |
| `sweep_state` | `RsaStore.record_sweep` when a sweep persists; the agent reads via `get_rsa_trade` | `status`, `observed_qty`, `expected_post_qty`, `last_checked`, `sold_at` |

`sweep_history` keeps every observation. The agent never writes these tables directly: positions exist because the agent called `record_rsa_trade` after a live buy (ADR 0002's lazy discovery describes the older flow; the ledger now writes positions at buy time). `run_sweep(dry_run=True)` is the default and writes nothing; `run_sweep(dry_run=False)` records each position whose holdings were actually read, the same write `python3 src/main.py sweep --from-trade <id>` does. `sell_arrived` always sweeps as a dry run.

`record_rsa_trade` refuses, writing nothing, when the execution was for another ticker, was a dry run, placed no leg, has a quantity that is not a whole number >= 1, has an unreadable ratio or date, or exactly duplicates an open trade's positions (the response then carries the existing `trade_id`). Because nothing marks a trade closed (see below), the duplicate refusal also applies to a genuine re-buy of the same play with identical positions after a sell.

## Termination conditions

An RSA agent loop **must** name explicit termination conditions in the agent's own prompt. The infrastructure provides primitives; the agent is responsible for using them.

| Condition | What stops the loop |
|-----------|---------------------|
| **Max iterations** | Stop after N sweep cycles even if positions remain. Suggested default: 30 (≈1 month at daily cadence). |
| **Max wall-clock** | Stop after T hours of agent execution time, independent of iteration count. |
| **Max sell spend** | Stop if cumulative sell-side dollars exceed a configured cap (mirrors per-day buy limit). |
| **Principal halt** | Any non-OK response to the principal's confirmation prompts halts the loop. |
| **Circuit breaker open** | If `list_brokers` shows N+ brokers with `breaker_open: true`, the agent halts and escalates. |
| **All positions sold** | When the agent's own record of executed sells covers every position of the trade, the loop is complete. The ledger does not record this: `RsaStore.mark_sold` exists but nothing calls it, so `sold_at` stays empty and `get_rsa_trade` / `status` keep showing the trade open. |

Agents that run unbounded against a live broker layer are the classic blowup. Don't ship an RSA loop without explicit termination conditions.

## The two-step gate (non-negotiable)

Every order — buy AND sell, every iteration of the loop — goes through the two-step propose/execute flow:

1. **propose_order** — agent supplies intent, router runs the enforcement pipeline (freeze, circuit, settled cash, reconciliation, limits; see "What the gates do not cover today" for which of those can fire), audit log gets a `propose` entry, per-leg tokens get minted. Returns `proposal_id`.
2. **principal confirmation** — agent surfaces the proposal_id + estimated_usd + skipped_brokers to the principal. Live execution requires explicit `--live` from a human.
3. **execute_order** — agent calls with `proposal_id`. Router looks up per-leg tokens; each broker leg validates its own token against its single-target intent and places the order. Per-leg outcomes return in the response; partial failure is first-class. A leg counts as placed only when the broker's trade function returns `True`. The converse does not hold: most brokers catch an exception raised while placing and report the account as not placed, and Chase and Wells Fargo still return `False` for some post-submit outcomes, so a failed leg there is not proof that nothing was placed (see "Trade outcomes today" in `CLAUDE.md`).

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
