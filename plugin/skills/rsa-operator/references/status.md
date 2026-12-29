# Status

**Goal:** A quick, read-only digest of RSA state. No MCP calls, no approvals, no state
changes.

## Steps

1. Run `src/main.py status --output json` with the repo's virtualenv interpreter, from the
   repo root.
2. Render a compact digest from the JSON (top-level keys: `generated_at`, `trades`,
   `calendar_signals`, `buy_signals`, `pending_sell_triggers`):
   - **Trades** — one line each: ticker, split ratio, expected split date, position
     count and their statuses. The ledger never records a sale, so `sold_at` is always
     null and every trade is listed; do not read a long list as a long list of live
     positions.
   - **Positions by state** — roll up all positions across trades by `status` (`never-swept`
     where it is null, otherwise the last sweep status such as `share_arrived` or
     `awaiting_split`; there is no `sold` status), so the shape is visible at a glance
     rather than only per-trade.
   - **Signal counts** — `calendar_signals`, `buy_signals`, `pending_sell_triggers`, each
     broken down by status bucket.
3. If the command fails (non-zero exit, unparseable JSON), report the raw error. Do not
   guess at state.

No approval gates apply. This workflow never calls `propose_order`, `execute_order`,
`run_sweep`, or any other state-changing tool.
