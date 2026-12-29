# Sweep

**Goal:** For trades past their expected split date, find shares that have arrived
post-split and sell them, with an explicit human "yes" before any live sell.

## Step 1 — Snapshot open trades

Two ways in:

- **Broad check:** run `src/main.py status --output json` with the repo's virtualenv
  interpreter, from the repo root. Gives every open trade, its positions, and signal
  counts in one shot.
- **Single known trade:** `get_rsa_trade(trade_id)` via MCP. Read-only; returns the
  `rsa_trades` row plus all `rsa_positions` rows for that id.

Either way, identify every trade whose `expected_split_date` is on or before today. The
ledger never records a sale (`sold_at` is always empty, and `sold` is not a sweep
status), so every recorded trade reads as open: work out which ones you have already
sold from this session and from the operator, not from the snapshot.

## Step 2 — Sweep each due trade

```
run_sweep(trade_id=<id>, dry_run=false)
```

`dry_run=false` classifies every position against live broker holdings AND writes the
classification to `sweep_state`. This is a real state-changing call even though it never
places an order.

Per-position `resolved_status` values: `share_arrived`, `processing`, `ambiguous`,
`awaiting_split`, `fractional_pending`, `skipped` (the broker has no session, so nothing
was read), `error` (the read failed; see `error`). Neither `skipped` nor `error` is
written to `sweep_state`. `symbol` is where the shares were seen: the ticker, or its
temporary `<ticker>D` symbol during reorganisation (a broker that shows nothing under the
ticker is read a second time under `<ticker>D`). `sell_arrived` never proposes a sale
under the temporary symbol (the freeze list matches the exact ticker); it lists those
legs under `not_proposed` for the operator to decide.

## Step 3 — Judge each position against its own clearing tier

Read `references/broker-settlement.md` for what "normal" looks like per tier, and
`BROKER_PROFILES` in `src/rsa_domain/sweep.py` for the live numeric windows. Do not hardcode
timings into your report; read the file if precision matters.

Present each position's `resolved_status` next to what is expected for **its own
broker's tier**. An Apex-cleared broker showing 0 shares three weeks after the split is
behaving normally; a self-clearing broker doing the same is stuck. Flag anything late
relative to its own tier, never relative to the fastest broker.

## Step 4 — Sell arrived legs

For every leg classified `share_arrived`:

```
sell_arrived(trade_id=<id>, price=<approved positive limit price>)
```

This internally re-sweeps (dry-run) and proposes a sell for the arrived legs it can sell
safely, grouped by observed quantity, so it can return more than one `proposal_id` when
arrived quantities differ across brokers.

Present ALL returned proposals, including any `ok:false` groups with their
`reason` / `detail`, and the `not_proposed` list (Step 5). Do not hide gate rejections.
**Get an explicit "yes" per proposal** before executing; a multi-group return means
multiple separate approvals, not one blanket yes.

For each approved proposal:

```
execute_order(proposal_id=<id>, dry_run=false)
```

Report per-leg results (`success_count` / `failure_count`, plus reason and detail for any
failed leg).

## Step 5 — Read `not_proposed`

`sell_arrived` adds a `not_proposed` list to its result, only when it is non-empty. Each
entry names a `broker`, `account_id`, `symbol`, `observed_qty` and a `reason`. These are
arrived positions the tool would not sell, and none of them is retried or worked around:

- `held_under_temporary_symbol` — the shares are under `<ticker>D`. Selling there would
  bypass a freeze on the ticker, so it is the operator's call.
- `blind_broker_positions_not_all_arrived` — the broker is account-blind: its one sell
  order is placed in every account on the login, so it is only proposed once every
  position at that broker has arrived. Some here have not.
- `blind_broker_accounts_hold_different_quantities` — an account-blind broker whose
  accounts hold different quantities, so no single order size is right for all of them.
- `blind_position_at_account_scoped_broker` — a position recorded under the blind
  placeholder at a broker that can target one account (Robinhood, Fennel, TastyTrade); no account is
  named to sell from.

Report each with its reason and leave the decision to the operator. Live proposals
require both a named account and fill lookup (currently TastyTrade only).
Robinhood and Fennel can target accounts but cannot yet reconcile fills automatically.
Blind destinations are excluded even when holdings happen to match. `loop_limit` requires operator review.

A leg that does reach `execute_order` addressed to a real account on an account-blind
broker still fails with `reason="account_scoped_dispatch_unsupported"`; `sell_arrived`
does not build such legs, so seeing it means the order was proposed some other way.
Surface it and do not retry.

## Step 6 — Summary

Report: trades swept, positions by resolved status, sells proposed / executed / failed,
and everything left under `not_proposed` with its reason.
