
<h1 align="center">StockShotGun</h1>
<p align="center">
  A one click solution to submitting orders to multiple brokers at the same time
</p>

## About The Project
I partake in [Reverse Split Arbitrage](https://www.reversesplitarbitrage.com/) and wanted to semi-automate the buying and selling of tickers that were going through a reverse split instead of scrambling around each brokerage to get orders in manually.

## Current Broker Support
Thirteen brokers, all enabled. `src/brokers/registry.py` is the source of truth.

* **Robinhood**: username, password and MFA setup token
* **Tradier**: access token
* **TastyTrade**: OAuth client id, client secret and refresh token
* **Public**: API secret
* **Firstrade**: username, password and MFA token
* **Fennel**: personal access token
* **Schwab**: API key and secret (OAuth; token cached in `tokens/`)
* **BBAE Pro**: email and password
* **SoFi**: username, password, optional TOTP secret
* **Webull**: official OpenAPI signed key (`WEBULL_APP_KEY` / `WEBULL_APP_SECRET`) plus a verified trade token (`./stockshotgun webull-token`)
* **Wells Fargo**: username and password (browser automation)
* **Chase**: username and password (browser automation)
* **Fidelity**: one-time interactive sign-in (`./stockshotgun fidelity-login`), then the saved session is reused headlessly

## Getting Started
To try the router and rehearse an order without signing in, start with the
[Agentic mode demo](#agentic-mode). For broker access, run `uv sync --locked`
from the checkout, then `./stockshotgun setup`. The setup wizard stores broker
credentials in `.env`.

The SEC EDGAR split scan (`scan_split_filings`, `find_split_filings`) also needs `SEC_USER_AGENT` in `.env`: the SEC refuses generic User-Agents, so give a name and a contact address, e.g. `SEC_USER_AGENT="StockShotGun you@example.com"`.

## Usage
Rehearse `buy` or `sell` with mock brokers. The optional number after the
symbol sets a limit price. Omitting it keeps the market-order syntax for
rehearsal; live orders require a price bound.

```bash
.venv/bin/python stockshotgun --mock-brokers --dry-run buy 10 TSLA
.venv/bin/python stockshotgun --mock-brokers --dry-run sell 1 TSLA 25
```

Run `./stockshotgun` without arguments for the interactive TUI. It can submit
live orders; press `q` from the broker list to quit without submitting.

## Agentic mode

### Rehearse a $50 TSLA buy without a broker login

From a clean checkout with `uv`, Python 3.14, Bash 4.1+ and `jq`, run this block.
It starts the router, lists brokers over MCP stdio, then closes the server.
The CLI simulates one share at a $25 limit at each of two mock brokers.

```bash
uv sync --locked && env -i PATH="$PATH" TMPDIR="${TMPDIR:-/tmp}" bash -eu <<'DEMO'
export PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1
state=$(mktemp -d)
export HOME="$state" SSG_STATE_DIR="$state" SSG_DB_PATH="$state/demo.sqlite3" SSG_MCP_LOG_DIR="$state"
coproc ROUTER { PYTHONPATH=src exec .venv/bin/python -m agentic.router; }
server=$ROUTER_PID
send() { printf '%s\n' "$1" >&"${ROUTER[1]}"; }
receive() { IFS= read -r -t 15 reply <&"${ROUTER[0]}"; jq -er "$1" <<<"$reply"; }
send '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"demo","version":"1"}}}'
receive 'select(.id == 1) | .result.serverInfo.name'
send '{"jsonrpc":"2.0","method":"notifications/initialized"}'
send '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_brokers","arguments":{}}}'
receive 'select(.id == 2 and .result.isError == false) | .result.structuredContent.brokers[].broker'
fd=${ROUTER[1]}; exec {fd}>&-; wait "$server"
.venv/bin/python stockshotgun --mock-brokers --dry-run --output json buy 1 TSLA 25 --broker Robinhood --broker Fennel
DEMO
```

Look for `ssg-router`, the broker names and a JSON result with `mock: true`,
`dry_run: true` and `successful: 2`. These are simulated results, not fills.

### How it works

StockShotGun also exposes itself as an MCP server, so any MCP-aware agent
(Claude, a local DA, an external orchestrator) can drive the full multi-broker
fan-out through one tool surface. Compared to a single-broker MCP like
Robinhood's first-party offering, StockShotGun gives the agent one call that
fans out across all 13 integrated brokers — the coordination problem this
project was built to solve.

**Architecture** — one `ExecutionEngine` (`src/execution/engine.py`) that the CLI, the
TUI and the router MCP all sit on, plus one shared `enforcement` library every
order path goes through. The router MCP (`python -m agentic.router`) is the
agent's surface and runs every enabled broker in-process; enforcement runs the
safety gates (dollar limits, freeze list, circuit breaker, per-leg confirmation
tokens with intent-binding hashes, idempotency, audit log). A generic per-broker
MCP entrypoint (`python -m agentic.broker <Name>`) serves a single broker over
stdio for credential isolation; the default router does not use it.
See [ADR 0003](docs/adr/0003-mcp-fanout-architecture.md) and
[ADR 0006](docs/adr/0006-execution-engine-as-core.md) for the decision
rationale and [docs/agentic/RSA_AGENT.md](docs/agentic/RSA_AGENT.md) for the
RSA agent workflow.

The mock CLI simulates broker responses, not live eligibility or enforcement.
Live orders route through the enforcement gate before dispatch.
On the agent surfaces, live orders require the explicit two-step propose →
execute flow — there is no single-call live order primitive, by design.

### Live admission and recovery

**Integration does not imply trading eligibility.** Live orders require a finite positive limit. One engine leg must represent one named account. Only TastyTrade currently supports live orders. Robinhood and Fennel support named dispatch but lack verified fill lookup, so live buys **and sells** are excluded. The other ten brokers cannot bound live fan-out. Holdings and rehearsals remain available. Buys also require an eligible cash account. A missing account snapshot or day-trade count is not zero.

TastyTrade defines [`cash-balance` as settled cash](https://developer.tastytrade.com/docs/concepts/positions-and-balances/). Buys require zero pending cash. Withdrawal availability and available trading funds can reduce the usable amount, never raise it. Outstanding commitments are reserved against it. The provider reads positions and status when planning. Reconciliation compares them to the selected ledger. The manual CLI buy exception `--force-reconcile REASON` requires a terminal, one explicitly named account and a measured discrepancy. It is audited, never available to automatic flows. Use a short non-sensitive review label. Automation takes a separate `--order-limit SIDE:TICKER=PRICE` per side and symbol.

`SSG_PROPOSAL_TTL_S` defaults to 300 seconds. `SSG_RECONCILIATION_EPSILON` defaults to zero. `SSG_CIRCUIT_THRESHOLD` defaults to three consecutive errors at one broker. The global stop persists in the shared audit history. Optional `SSG_MAX_FILL_DEVIATION_PCT` and `SSG_MAX_DRAWDOWN_PCT` are percentages greater than zero through 100. A recorded fill missing a configured reference halts trading. This is not a continuous account monitor.

The local operator commands under `PYTHONPATH=src .venv/bin/python -m agentic.cli` are `record-fill`, `reset-halt` and `reset-loop`. Check each command's `--help` for required evidence. These require an interactive review, never an MCP invocation. Record only broker-confirmed fills using the accepted leg's idempotency key and the broker fill ID. Approval, acceptance, and a holdings change are not fill receipts.

TastyTrade fills returned at placement are linked immediately. Before another eligible live plan the engine checks outstanding order IDs, including after a restart. To refresh without proposing, run `PYTHONPATH=src .venv/bin/python -m agentic.cli --json sync-fills`. This reads broker orders and updates the local audit log, never places or cancels. It reports orders checked, fills recorded and orders pending. Retry a failed sync, **not the order**. No background polling occurs when idle. Older receipts without an order ID still need manual reconciliation. A new placement missing a valid ID halts trading; even after a halt reset its buy reservation remains held indefinitely. An inconsistent cancellation or changed order can block further live plans until the broker supplies verifiable evidence. Configured quote or equity checks halt when the broker fill lacks those references.

Verification uses `scripts/verify.sh` on Linux with `bubblewrap` for the network-isolated MCP tests. See [state transitions](docs/state-machines.md) for operator holds and recovery.

### Starting the router MCP for agent consumption

```bash
# Stdio MCP server — connect from Claude Desktop, MCP Inspector, etc.
PYTHONPATH=src uv run python -m agentic.router

# A single-broker MCP server (one process, for credential isolation). One
# generic entrypoint serves any broker in the registry — ADR 0004 superseded
# ADR 0003's per-broker modules.
PYTHONPATH=src uv run python -m agentic.broker Fennel
```

The router exposes 16 agent-facing tools:

| Tool | Purpose |
|------|---------|
| `list_brokers` | Per-broker health + capability flags |
| `get_holdings` | Fan-out holdings query (credential-shaped fields stripped) |
| `propose_order` | Mint a fan-out proposal — runs full safety pipeline |
| `execute_order` | Execute a previously minted proposal with per-leg tokens |
| `place_order` | Convenience: propose + dry-execute in one call (a live order needs a `proposal_id`) |
| `get_rsa_trade` | Read an RSA trade's positions + sweep state |
| `run_sweep` | Classify positions against current broker holdings (`dry_run=False` records each observation) |
| `sell_arrived` | Propose sells for every ARRIVED leg in an RSA trade; positions it cannot sell safely come back under `not_proposed` |
| `record_rsa_trade` | Register an agent-placed buy into the sweep lifecycle |
| `recap_ingest` | Parse a chat recap into buy / sell-trigger / research / TBA pipelines |
| `scan_signals` | Poll the Nasdaq splits calendar and FINRA's OTC Daily List for reverse-split signals |
| `scan_split_filings` | Stage SEC EDGAR filings that mention a reverse split as leads |
| `find_split_filings` | Live lookup of one issuer's reverse-split filings |
| `dismiss_edgar_lead` | Dismiss an EDGAR lead with a reason |
| `promote_signal` | Promote a calendar signal into the buy queue |
| `dismiss_signal` | Dismiss a calendar signal with a reason |

The RSA and signal tools live in `src/agentic/router/rsa_tools.py` over `RsaService`
(`src/rsa_domain/service.py`).

## Special Thanks
* [NelsonDane](https://github.com/NelsonDane/)
  * [public-invest-api](https://github.com/NelsonDane/public-invest-api)
  * [fennel-invest-api](https://github.com/NelsonDane/fennel-invest-api)

## To Do
* Add encryption to credentials
* Fully automate by tracking FINRA and/or SEC filings
* Add more brokers
* Add per trade logging to a CSV
* maybe add a menu with entries for buy sell setup, to avoid having to rerun script after setup.
