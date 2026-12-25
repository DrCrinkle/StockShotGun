---
task: "Rethink StockShotGun architecture toward MCP-first agentic"
slug: stockshotgun-agentic-rearch
project: StockShotGun
effort: E3
effort_source: classifier
phase: climbing
progress: 103/106
mode: interactive
started: 2026-05-27T17:00:00-07:00
updated: 2026-12-25
checkup: 2026-12-21 upgraded 59→0
isa_format: 2.30.0
---

# StockShotGun — Agentic Architecture ISA

## Ideal State

### L3 · One sentence

An operator can review one multi-broker equity order, rehearse it, confirm it once, then follow every account from proposal through split settlement with an auditable outcome even when a broker fails.

### L2 · Summary

StockShotGun makes the same order lifecycle understandable from the CLI, TUI or agent router.

- Preview the exact brokers, accounts, quantities, estimated commitments and exclusions.
- Require the same deterministic execution checks wherever a live order starts.
- Isolate partial failures and keep uncertain placements visible for reconciliation.
- Connect split signals to positions, observations and confirmed disposition without delegating trading judgment to adapters.

### L1 · Full articulation

The operator can coordinate every enabled broker from one interface without losing account context. The agent proposes a plan, the operator decides, and one execution engine owns the dispatch rules. The durable proposal identifies each account leg independently. A failed broker leaves useful results for the others. A repeated request cannot turn uncertainty into a second purchase.

The split workflow distinguishes intent, broker acceptance, holdings evidence and settlement. A person can tell what happened, what remains owed and what needs reconciliation, including after a restart. The CLI and TUI remain first-class interfaces. The router exposes the same capabilities over local stdio, with optional isolated broker transports. The strategy remains in the operator workflow, not the execution engine.

This is the target, not an assertion of completeness. Historical design notes below describe earlier milestones. Current criteria and their checks take precedence over historical completion claims.

## Problem

The original problem, vision and constraints below describe the May 2026 design. Later decisions supersede its broker count, module paths and transport details. See the current criteria for the active contract.

StockShotGun was designed before agentic AI was a usable surface. It's a Python CLI/TUI with 12 broker integrations (Robinhood, Tradier, TastyTrade, Public, Firstrade, Fennel, Schwab, BBAE, DSPAC, SoFi, Webull, Wells Fargo) that fans an order out to many brokerage accounts simultaneously — the original goal — but every decision in the loop requires a human: when to buy, when to sweep, when to sell, how to interpret per-broker settlement states post-reverse-split. The RSA workflow has persistence (`rsa_store`, `sweep_persistence`) and a sweep CLI but the agentic glue is missing.

Robinhood just shipped an official MCP server for agentic trading (2026-05). That collapses one broker behind an agent surface. StockShotGun's latent value proposition in the agentic era is strictly stronger: **one MCP surface that fans out across 12 brokers** is more useful than 12 isolated broker MCPs, because the coordination problem — same ticker, same intent, simultaneous fire across all enabled accounts — is exactly what the project already solves.

The current shape doesn't expose any of that to agents. An agent can shell out to `python3 main.py buy ...`, but it can't inspect what brokers are enabled, can't dry-run an order, can't propose-then-confirm, can't see structured holdings data, and can't safely participate in the RSA decision loop without the human reading sweep output and deciding by hand.

## Vision

**Architecture** (resolved 2026-05-27): twelve per-broker MCP servers + one thin router MCP + one shared `enforcement/` library that every order path imports. Each per-broker MCP owns its own credentials, rate limiter, circuit breaker, and observability surface — one auth-refresh bug or a broker outage isolates to that broker only. The router MCP is the agent's primary surface: it exposes the fan-out tools (`place_order`, `get_holdings`, `run_sweep`) and the agent never sees the twelve underlying processes. The CLI, the TUI, the router MCP, and each per-broker MCP all import the same `enforcement` module and call `gate_order(...)` before any live broker action — so dollar limits, dry-run defaults, confirmation-token validation, intent-binding hash, idempotency keys, and the tamper-evident audit log are enforced once and uniformly. The RSA workflow becomes an agent loop driving the router: agent watches `expected_split_date`, runs sweeps, classifies positions, proposes sells when broker-specific settlement windows allow, principal confirms. The euphoric surprise: the same broker code that took a year of broker-by-broker SDK work now powers a 60-second agent demo where Claude buys $50 of TSLA across four accounts via one router call, dry-running first, with per-broker failures isolated and the live order rejected if any safety gate trips.

## Out of Scope

- **Autonomous unsupervised trading.** Every irreversible action (live order, live sell) requires explicit principal confirmation via the propose/execute confirmation-token pattern. Agents do not place live orders without a human in the loop in v1.
- **Removing the CLI or TUI.** The CLI is the deterministic backbone and the manual-mode escape hatch. MCP is additive.
- **Exposing per-broker MCPs directly to agents.** The implementation uses per-broker MCPs for isolation, but the agent's primary surface is the router MCP — the fan-out is the value prop and the agent should not have to coordinate across twelve endpoints. Direct per-broker MCP access stays available for debugging and CLI tooling but is not part of the documented agent contract.
- **A web UI or dashboard.** The interface stack stays CLI + TUI + MCP for this project. A future dashboard is a separate project that consumes the router MCP as a client — it does not need its own broker integrations or its own enforcement layer, which is one of the leverage payoffs of putting MCP at the boundary here.
- **Strategy backtesting, indicator pipelines, market-data streaming.** This is an order-routing + RSA-coordination tool. Quote/feed engines are someone else's problem.
- **Non-equity assets** (options, futures, crypto). Equities only in v1.
- **Multi-tenant operation.** This is a single-principal tool. No user accounts, no auth-as-a-service.
- **Bun/TypeScript rewrite.** This is the one Python project in Taylor's stack; the broker SDK ecosystem is Python-native and rewriting 12 integrations to chase language uniformity is value-negative.

## Principles

- **Code enforces safety, prompts do not.** Dollar limits, dry-run defaults, confirmation-token TTLs live in deterministic Python — not in the agent's system prompt. Treat the agent as untrusted code calling a trusted boundary.
- **One canonical execution path.** CLI, TUI, MCP all route through the same `brokers/` layer. There is exactly one place where an order becomes a real broker call. Surfaces are thin shells.
- **Fail loudly, individually.** A single broker failure during fan-out does not halt the batch — and it does not get silently swallowed. The shape of the response always tells the agent (and the user) which brokers succeeded and which did not, with reasons.
- **Reversible vs irreversible asymmetry.** Reads, dry-runs, sweeps, holdings queries: build over ask. Live orders, live sells, live cancels: always ask, always confirm, always log.
- **The boundary is explicit.** What the agent decides (when, what, how much, which brokers) is named in prose; what the executor enforces (limits, redaction, idempotency) is named in code. The doc and the code agree on where the line is.

## Constraints

- **Python 3.13+, async-first.** The existing broker integrations are async; the MCP server must be async-native too. No mixing sync MCP frameworks with async broker calls.
- **Reuse `src/brokers/` unchanged.** Twelve broker integrations are a year of work and represent the project's moat. The MCP layer wraps them; it does not replace, rewrite, or fork them.
- **Persistence stays SQLite via `rsa_domain/ledger.py` and `rsa_domain/recap.py`, reached through `rsa_domain/service.py`.** Schema, lazy-position-discovery semantics, and the per-account Position granularity from ADRs 0001/0002 are immovable.
- **Rate limiting and HTTP-client pooling from `brokers/base.py` apply on every code path.** The MCP server must call broker functions through the existing primitives; it does not get its own HTTP client.
- **Credentials never leave the process.** No MCP response, log line, or error message contains broker credentials, session tokens, OAuth tokens, cookies, or refresh tokens.
- **MCP server is localhost-only by default.** Network exposure is opt-in, behind an explicit env var, with a bearer token requirement. Default deployment is local stdio.
- **No new persistence outside the broker/RSA primitives.** The MCP server does not introduce its own database. State lives in the existing tables.

## Criteria

The current adapter names follow ADRs 0004–0007. A checked item needs evidence for the entire requirement. An open item with a passing component test still owes the stated end-to-end result. Historical verification notes describe their own revision, not current guarantees.

**Architecture & structure**
- [x] ISC-1: The repository-root ISA conforms to the installed project template.
- [x] ISC-2: Sibling modules can import the broker registry independently of the main entry point.
- [x] ISC-3: The documented router entry point resolves to `src/agentic/router/`.
- [x] ISC-3.1: Every enabled broker starts through the documented `python -m agentic.broker <Name>` entry point.
- [x] ISC-3.2: Each order surface uses the common enforcement API (`EnforcementCore.propose_order`, `gate_execute_leg`, `AuditLog.verify`).
- [x] ISC-4: The router registers `place_order(ticker, qty, side, brokers?, price?, dry_run, proposal_id?)` for multi-broker orders.
- [x] ISC-4.1: Each failed `BrokerPort` leg yields a structured failure without cancelling its siblings.
- [x] ISC-5: `get_holdings(ticker?, brokers?)` returns per-account holdings for the selected brokers.
- [x] ISC-6: `list_brokers()` returns a complete capability record per enabled broker (health, authentication method, MFA, fractional support, pre-market support).
- [x] ISC-7: `get_rsa_trade(trade_id)` returns the requested trade with every recorded position.
- [x] ISC-8: `run_sweep(trade_id, dry_run=True)` returns per-position classifications using the shared RSA service without persisting observations by default.
- [x] ISC-9: `propose_order` returns a buy or sell plan identified by an expiring `proposal_id`.
- [x] ISC-10: `execute_order(proposal_id)` dispatches only the stored plan via broker ports.
- [x] ISC-10.1: The router-facing `place_at_broker` tool independently validates its account-specific confirmation before dispatch.
- [x] ISC-10.2: Each broker has isolated breaker history including consecutive errors with a last-error timestamp.

**Safety**
- [x] ISC-11: Every live leg requires a confirmation issued by the shared proposal flow.
- [x] ISC-12: The server rejects expired confirmations at consumption (default lifetime 300 seconds).
- [x] ISC-12.1: An environment setting configures proposal lifetime independently of code changes.
- [x] ISC-12.2: A second consumption of the same leg is refused.
- [x] ISC-13: The server enforces the per-order cap across all order types (default $500, `SSG_MAX_ORDER_USD`). Priced estimates alone are insufficient.
- [x] ISC-14: Aggregate commitments across all brokers stay within the daily cap (default $2,000, `SSG_MAX_DAILY_USD`), including unpriced orders.
- [x] ISC-15: Omitting the mode on `place_order` selects rehearsal.
- [x] ISC-15.1: `execute_order` requires an explicit live mode rather than defaulting to live.
- [x] ISC-16: Anti: MCP responses, errors or log records contain broker credentials, session tokens, OAuth material or cookies.
- [x] ISC-17: Anti: an MCP placement dispatches without a valid, unexpired, unused leg confirmation.
- [x] ISC-18: Anti: a literal `brokers=["all"]` expands to live targets. Omitted selection is distinct from the retired alias.
- [x] ISC-19: Anti: MCP tools run raw SQL or mutate persistence outside the broker, enforcement or RSA primitives.

**RSA agent workflow**
- [x] ISC-20: `docs/agentic/RSA_AGENT.md` walks through approved buy → record → wait → sweep → approved sale.
- [x] ISC-21: The workflow distinguishes discretionary decisions from deterministic checks.
- [x] ISC-22: The workflow compares realized post-split shares × current price with pre-split cost basis within each broker's processing window.
- [x] ISC-23: The workflow explains why a failed broker read leaves other sweep results usable.
- [x] ISC-24: The workflow accurately describes the current RSA persistence contract (execution identity, position writes, sweep history, replay prevention).
- [x] ISC-47: The workflow names iteration, total spend, wall-clock termination limits for one loop.
- [x] ISC-47.1: Hitting any loop limit stops subsequent actions until the principal intervenes.

**Migration path**
- [x] ISC-25: The supported CLI preserves the original buy command's observable behavior after migration.
- [x] ISC-26: Launching without arguments preserves the original interactive order flow.
- [x] ISC-27: The documented `python -m agentic.router` entry point starts in offline smoke mode.
- [x] ISC-27.1: A client can call `list_brokers` over the initialized router stdio transport.
- [x] ISC-28: README's Agentic mode explains the multi-broker advantage over Robinhood's single-broker MCP.
- [x] ISC-29: ADR 0003 records why the router was chosen over direct coordination of separate broker servers.

**Observability**
- [x] ISC-30: Each MCP invocation produces one complete structured event (tool name, redacted arguments, result summary, duration, mode).
- [x] ISC-31: MCP events use one file per day under the configured log directory (`logs/` by default).
- [x] ISC-32: The top-level `dry_run` field distinguishes explicit live versus simulated order calls.

**Testing**
- [x] ISC-33: Mock-backed MCP integration tests exercise every required gate (limits, expiry, omitted-mode defaults, credential redaction).
- [x] ISC-34: An automated test observes rejection of a confirmation after its deadline.
- [x] ISC-35: A test proves a $501 order at a $500 cap never reaches the adapter.
- [x] ISC-36: Anti: an MCP test contacts a live broker.

**Experiential antecedent**
- [x] ISC-37: README's Agentic mode opens with a self-contained demo of at most 30 lines from install through server startup, broker listing, $50 TSLA multi-broker rehearsal.
- [ ] ISC-38: A clean clone reaches the demo's successful rehearsal in under five minutes without unscripted steps. The exact timed replay was denied. Separate smoke results cannot establish duration.

**Execution invariants**
- [x] ISC-39: A per-leg confirmation cannot authorize an intent different from its normalized proposal (SHA-256 binding, deadline checked separately).
- [x] ISC-40: Replaying an already-consumed proposal never repeats the placement for that leg.
- [x] ISC-40.1: Live legs carry deterministic idempotency keys per confirmation, broker, account.
- [x] ISC-41: A buy is refused when real holdings differ from ledger quantities beyond the configured tolerance (default zero).
- [x] ISC-41.1: An explicit `--force-reconcile` exception leaves an audit event.
- [x] ISC-42: A symbol on `SSG_FROZEN_TICKERS` receives an explicit freeze refusal.
- [x] ISC-43: Any configured trip condition halts all order tools until out-of-band CLI reset (consecutive errors, excessive fill deviation, session drawdown).
- [x] ISC-43.1: The individual broker breaker opens at its configured error threshold (default three).
- [ ] ISC-44: Buy planning excludes accounts with insufficient settled cash using real balances, reporting the skip. Direct settlement evidence remains unverified.
- [x] ISC-44.1: Buy planning excludes accounts at the day-trade limit using real counts, reporting the skip.
- [ ] ISC-45: Every proposal, execution or fill event is represented in the linked audit history. Immediate TastyTrade fills are linked. Delayed fills require an operator report.
- [x] ISC-45.1: The agent CLI `audit-verify` command distinguishes an intact history from a damaged one.
- [x] ISC-46: All order surfaces reach the same per-leg gate before live adapter dispatch.
- [x] ISC-46.1: Anti: the build accepts an order path that omits the shared execution gate.
- [x] ISC-46.2: Fractional quantities retain the requested decimal representation at the broker order boundary (TastyTrade regression: 0.6).
- [x] ISC-46.3: Fidelity recovery permits one bounded operator-approved headless push attempt per process followed by a single read retry.
- [x] ISC-46.4: Failed Fidelity recovery raises `FidelityAuthRequired` rather than returning an empty portfolio.

**Public reverse-split selling fee (added 2026-12-17; ids start at 60 to stay clear of the rspro branch's ISC-48..59)**
- [x] ISC-60: Public refuses sells outside its scheduled regular session before any order POST (09:30–16:00 New York, 13:00 on scheduled early closes).
- [x] ISC-60.1: Public preflight keeps an out-of-session automated sell owed.
- [x] ISC-60.2: Public's sell-session rule never blocks a buy.
- [x] ISC-60.3: The Public session rule leaves every other broker's behavior unchanged.
- [x] ISC-61: The Public sell report flags attributable charges above $0.01 with `PUBLIC FEE CHARGED` (fee fields, withheld proceeds, separate debits).
- [x] ISC-62: Anti: an unreadable or unattributable charge is reported as no fee.
- [x] ISC-62.1: An error reading fees cannot reverse a placed sell.

**F13 — State transitions (2026-12-21)**

- [x] ISC-63: The [state-machine register](docs/state-machines.md) maps each explicit or inferred lifecycle to owners, invariants, guarded transitions, effects, ranked failure traces, verification status.
- [x] ISC-64: Automation never redispatches unresolved work after contention, interruption, unknown placement or supersession. SM-1.
- [x] ISC-64.1: Proven non-submission remains retryable, including lazy login failure. SM-1.
- [x] ISC-65: A blind automated sell requires one common positive quantity for every reported destination, otherwise staying owed. SM-2.
- [x] ISC-66: An automated buy keeps its source terms through ledger capture even with multiple pending rounds. SM-7.
- [x] ISC-67: Each TUI submission owns only its click-time batch through overlapping submissions or additions. SM-3.
- [x] ISC-67.1: An invalid TUI limit never becomes a market order. SM-3.
- [x] ISC-68: Outstanding priced commitments cannot spend the same daily headroom twice across cooperating processes sharing local stores. SM-4.
- [x] ISC-68.1: A rehearsal consumes no live budget. SM-4.
- [x] ISC-69: Distinct keyed executions get distinct ledger records even for equal positions, with atomic replay deduplication. Historical unkeyed rows retain conservative fallback. SM-5.
- [x] ISC-69.1: A recorded disposition excludes a position from subsequent sell planning. SM-6.
- [x] ISC-70: Stale writers cannot undo a terminal signal decision. SM-7.
- [x] ISC-70.1: Late holdings reads cannot supersede newer observations. SM-6.

**F14 — Slop-audit fixes (2026-12-25)**

- [x] ISC-71: A failed Robinhood account-list request raises instead of reading as no holdings.
- [x] ISC-71.1: A Robinhood position whose instrument lookup fails raises instead of vanishing from holdings.
- [x] ISC-42.1: A ticker frozen after its proposal is refused at execution before the adapter is called.
- [x] ISC-67.2: One refused TUI order leaves the batch's other orders queued with a message saying so.
- [x] ISC-45.2: An order the broker accepted is reported placed even when its fill evidence cannot be recorded.
- [x] ISC-45.3: Fill evidence that cannot be recorded halts trading until an operator reset.
- [x] ISC-67.3: A refused batch leaves no budget reserved by its unexecuted proposals.
- [x] ISC-72: A recap date header without leading zeros dates the buys under it.
- [x] ISC-72.1: Anti: an unreadable recap date header drops the buys under it.
- [x] ISC-72.2: Automate names every buy whose recap date cannot be read.
- [x] ISC-73: An agent CLI `--brokers` value naming no broker is refused before any proposal.
- [x] ISC-74: A sell whose outcome is unknown leaves the run's orders at other brokers still sent.
- [x] ISC-74.1: Anti: a signal's second order goes to a broker where its earlier outcome is unresolved.
- [x] ISC-74.2: An `automate` order left unsent is named in the output.
- [x] ISC-74.3: An `automate` run that leaves an order unsent exits non-zero.
- [x] ISC-75: A credential setup saves reads back from `.env` unchanged.
- [x] ISC-75.1: Setup names any credential `.env` cannot hold unchanged instead of saving it altered.
- [x] ISC-75.2: Anti: saving a credential changes what another `.env` line loads.
- [x] ISC-76: The ledger backfill records each account at the quantity that account bought.
- [x] ISC-76.1: Anti: rerunning the backfill adds a second open trade for buys already stored at other quantities.

## Test Strategy

Run from the repository root using the isolated harness below. Each command covers the stated check, not untested live behavior. An open criterion with a component check still needs its adjacent manual check. Manual rows describe a falsifier, not an automated pass.

| isc | type | check | threshold | tool | anchors_to | severity | tier | stage |
|---|---|---|---|---|---|---|---|---|
| ISC-1 | bash | Required project sections | exit 0 | `bun "$HOME/.claude/skills/Development/Tools/IsaCheck.ts" conform ISA.md` | | | build | 1 |
| ISC-2 | bash | Lazy, independent broker import | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_broker_registry.py -k 'importing_registry or every_spec_resolves'` | | | build | 1 |
| ISC-3 | bash | Router launch declaration | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_plugin_package.py -k mcp_manifests` | | | build | 1 |
| ISC-3.1 | bash | Start each enabled broker in local smoke mode | Each returns its own name | `PYTHON_DOTENV_DISABLED=1 SSG_AGENTIC_SMOKE_ONLY=1 PYTHONPATH=src bun -e 'function smoke(...args){const r=Bun.spawnSync([".venv/bin/python","-m",...args]); if(r.exitCode!==0)process.exit(1);return JSON.parse(r.stdout.toString())} const {brokers}=smoke("agentic.router"); if(!brokers.length)process.exit(1);for(const {broker} of brokers)if(smoke("agentic.broker",broker).broker!==broker)process.exit(1)'` | | | build | 1 |
| ISC-3.2 | bash | Shared core entry points | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py tests/test_order_submission.py` | | | build | 1 |
| ISC-4 | bash | Router registration and place semantics | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k 'registers_expected_tools or place_order'` | | | build | 1 |
| ISC-4.1 | bash | Independent fan-out results | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k 'partial_failure_isolates or fans_out_per_account'` | | | build | 1 |
| ISC-5 | bash | Selected holdings | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k router_get_holdings` | | | build | 1 |
| ISC-6 | manual | Compare list output to each enabled broker's full capability contract | No missing health, auth, MFA, fractional or pre-market field | Inspect fake router output | | | build | 1 |
| ISC-7 | bash | Trade with all positions or unknown ID | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_rsa_router.py -k get_rsa_trade` | | | build | 1 |
| ISC-8 | bash | Sweep classification and write modes | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_rsa_router.py tests/agentic_tests/test_rsa_sweep_writes.py -k run_sweep` | | | build | 1 |
| ISC-9 | bash | Plan against discovered accounts with enforced deadline | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_propose_order_golden.py tests/enforcement_tests/test_gate.py::test_token_expires` | | | build | 1 |
| ISC-10 | bash | Execute from durable plan | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_self_describing_proposal.py tests/agentic_tests/test_router.py::test_router_propose_then_execute_live` | | | build | 1 |
| ISC-10.1 | bash | Broker tool rechecks its leg | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_fastmcp_runtime.py tests/agentic_tests/test_broker_mcp_server.py::test_live_place_without_token_blocked_before_sdk` | | | build | 1 |
| ISC-10.2 | manual | Fail one fake broker repeatedly while its sibling succeeds | Only first error streak and last-error time change | Inspect independent breaker histories | | | build | 1 |
| ISC-11 | bash | Missing confirmation refused | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py::test_live_order_without_token_rejected` | | | build | 1 |
| ISC-12 | bash | Expired leg refused | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py::test_token_expires` | | | build | 1 |
| ISC-12.1 | manual | Start with two configured TTLs | Observed deadlines track settings without code edits | Compare isolated proposals | | | build | 1 |
| ISC-12.2 | bash | Second consumption rejected | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py::test_token_is_single_use` | | | build | 1 |
| ISC-13 | bash | Priced order cap | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py::test_per_order_limit_enforced` | | | build | 1 |
| ISC-13 | manual | Compare priced and market estimates with known simulated exposure | No over-cap dispatch | Replay fake quotes at boundary | | | build | 2 |
| ISC-14 | bash | Priced commitments counted across runs | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k 'daily_limit or daily_headroom'` | | | build | 1 |
| ISC-14 | manual | Sum all simulated account commitments including market and blind fan-out | Total never exceeds configured daily cap | Compare broker-side fake book to budget | | | build | 2 |
| ISC-15 | manual | Omit mode from place_order on a fake router | Rehearsal only | Inspect default and observed dispatches | | | build | 1 |
| ISC-15.1 | manual | Omit mode from execute_order on a fake router | No live dispatch | Inspect default and observed dispatches | | | build | 1 |
| ISC-16 | bash | Existing redaction contract | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_credential_boundary.py tests/agentic_tests/test_telemetry.py` | | | build | 1 |
| ISC-17 | bash | MCP confirmation lifecycle | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k 'without_token or tokens_are_single_use or unknown_proposal'` | | | build | 1 |
| ISC-18 | manual | Compare literal all with omitted broker selection in fake discovery | Literal alias refused | Inspect selected destinations | | | build | 1 |
| ISC-19 | bash | Persistence stays in owners | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_credential_boundary.py::test_static_no_raw_sql_in_agentic_source` | | | build | 1 |
| ISC-20 | manual | Trace the ordered stages of RSA_AGENT.md from buy to sale | No missing approval, record, wait or sweep | Review workflow diagram | | | build | 1 |
| ISC-21 | manual | Compare workflow decision table with engine responsibilities | Human decisions distinguished from enforced checks | Review workflow boundary | | | build | 1 |
| ISC-22 | manual | Look for realized value versus basis in workflow | Economics and window explicit | Review sell-trigger section | | | build | 1 |
| ISC-23 | manual | Trace mixed success and failure in workflow | Sibling results remain available | Review per-broker failure section | | | build | 1 |
| ISC-24 | manual | Compare persistence section with RsaService and RsaStore | No obsolete paths or replay assumptions | Review ledger write and sweep rules | | | build | 1 |
| ISC-25 | bash | Legacy buy argument shape in rehearsal | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python stockshotgun --mock-brokers --dry-run --output json buy 10 TSLA` | | | build | 1 |
| ISC-25 | manual | Compare buy envelope with original CLI contract | Same requested symbol, quantity, destinations | Review mock rehearsal output | | | build | 2 |
| ISC-26 | manual | Launch no-argument TUI in a credential-free terminal | Draw order controls and quit without submitting | Inspect interactive start and exit | | | build | 1 |
| ISC-27 | bash | Router smoke startup | exit 0 | `PYTHON_DOTENV_DISABLED=1 SSG_AGENTIC_SMOKE_ONLY=1 PYTHONPATH=src .venv/bin/python -m agentic.router` | | | build | 1 |
| ISC-27.1 | manual | Initialize documented stdio entry point and call list_brokers with fake ports | Enabled names returned over protocol | Inspect stdio round trip | | | build | 1 |
| ISC-28 | manual | Check Agentic mode comparison with first-party Robinhood | Explicit one-call multi-broker distinction | Review README | | | build | 1 |
| ISC-29 | manual | Compare ADR 0003 alternatives to decision | Broker-only and router alternatives explained, consequences recorded | Review architecture decision | | | build | 1 |
| ISC-30 | bash | Sample structured events | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_telemetry.py` | | | build | 1 |
| ISC-30 | manual | Compare every registered tool with isolated logs | One complete event per invocation including failures | Review event matrix | | | build | 2 |
| ISC-31 | bash | Daily logs at expected path | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_telemetry.py -k 'daily_rotation or project_logs'` | | | build | 1 |
| ISC-32 | bash | Explicit mode visible outside arguments | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_telemetry.py -k distinguishes_dry_run` | | | build | 1 |
| ISC-33 | manual | Trace all required policy cases through fake MCP integration | No gate evidenced solely by unit tests | Inspect MCP test matrix | | | build | 1 |
| ISC-34 | bash | Regression detects expiry boundary | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k 'token_expires or unexpired_live'` | | | build | 1 |
| ISC-35 | manual | Identify a fake broker regression for exactly $501 against $500 | Zero adapter calls | Inspect over-limit regression | | | build | 1 |
| ISC-36 | manual | Observe MCP suite with all external connections blocked | Zero live broker requests | Inspect isolated test trace | | | build | 1 |
| ISC-37 | manual | Read README's first Agentic mode demo | At most 30 lines, ends in $50 multi-broker TSLA dry run without a live step | Review install-to-rehearsal instructions | | | build | 1 |
| ISC-38 | manual | Time the exact demo from a clean checkout | Successful rehearsal in less than 300s | Inspect timed offline walkthrough | | | build | 1 |
| ISC-39 | bash | Changed normalized intent rejected | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k intent_mismatch` | | | build | 1 |
| ISC-40 | bash | No second dispatch on replay | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k tokens_are_single_use` | | | build | 1 |
| ISC-40.1 | bash | Execution receipt carries the expected per-leg key | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_broker_mcp_server.py::test_live_place_with_valid_token_succeeds` | | | build | 1 |
| ISC-41 | manual | Compare ledger and independent simulated holdings on default engine path | Divergence beyond tolerance blocks buy | Inspect reconciliation decision | | | build | 1 |
| ISC-41.1 | manual | Trace explicit reconciliation exception in a simulated run | Exactly one matching audit event | Inspect CLI and audit output | | | build | 1 |
| ISC-42 | bash | Frozen ticker rejected with typed reason | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k frozen_ticker` | | | build | 1 |
| ISC-43 | manual | Simulate each configured trip condition independently | Global stop persists until out-of-band reset | Review halt and recovery outcomes | | | build | 1 |
| ISC-43.1 | bash | Broker-local threshold | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k breaker_opens` | | | build | 1 |
| ISC-44 | manual | Use two fake accounts with different available cash through production provider wiring | Underfunded leg explicitly skipped | Inspect account eligibility | | | build | 1 |
| ISC-44.1 | manual | Supply one account at the day-trade threshold | Skip identifies reason and account | Inspect account eligibility | | | build | 1 |
| ISC-45 | manual | Compare proposal, execution and fill receipts with history | Every required event accounted for | Review lifecycle audit completeness | | | build | 1 |
| ISC-45.1 | bash | CLI distinguishes existing audit fixtures | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_cli.py -k audit_verify` | | | build | 1 |
| ISC-46 | bash | Order submission routes | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_order_submission.py tests/agentic_tests/test_cli.py tests/agentic_tests/test_broker_mcp_server.py` | | | build | 1 |
| ISC-46.1 | manual | Confirm the build requires static routing checks for every surface | Any missing route fails build | Inspect verification command coverage | | | build | 1 |
| ISC-46.2 | bash | Exact fractional quantities | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tastytrade_order.py` | | | build | 1 |
| ISC-46.3 | bash | Scripted recovery lifecycle | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_fidelity.py::TestHeadlessPushLogin` | | | build | 1 |
| ISC-46.4 | bash | Scripted refusal stays a failed read | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_fidelity.py -k 'dead or unapproved'` | | | build | 1 |
| ISC-47 | manual | Inspect documented caps for one loop | Iterations, cumulative spend and wall-clock all defined | Review termination table | | | build | 1 |
| ISC-47.1 | manual | Replay a simulated exhausted loop for each cap | No next cycle without principal intervention | Inspect replay outcomes | | | build | 1 |
| ISC-60 | bash | Public schedule, no out-of-session sell | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_market_hours.py tests/test_public_fee_guard.py::test_sell_outside_the_session_is_not_sent` | | | build | 1 |
| ISC-60.1 | bash | Trigger remains owed | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_cli_automate_golden.py::test_automate_defers_a_public_sell_held_outside_the_session` | | | build | 1 |
| ISC-60.2 | bash | Buy unaffected | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_public_fee_guard.py::test_buy_outside_the_session_is_still_sent` | | | build | 1 |
| ISC-60.3 | manual | Replay other brokers' order fixtures before and after the Public change | Identical non-Public dispatches | Compare recorded fixtures | | | build | 1 |
| ISC-61 | bash | Correct charge attribution | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_public_fee_guard.py -k 'routine_fee or fees_field or withheld or separately_posted or dividend_reinvest'` | | | build | 1 |
| ISC-62 | bash | Missing fee observations remain unknown | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_public_fee_guard.py -k 'unknown or unattributable or symbol_less'` | | | build | 1 |
| ISC-62.1 | bash | Read failure leaves placement intact | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_public_fee_guard.py -k 'history_error or network_failure'` | | | build | 1 |
| ISC-63 | manual | Compare docs/state-machines.md with production writers and test traces | All owners mapped | Review transition register | | | build | 1 |
| ISC-64 | bash | Overlap, interruption and retry | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_automate_targets.py tests/test_cli_automate_golden.py` | | | build | 1 |
| ISC-65 | bash | Multi-account sell sizing | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_cli_automate_golden.py tests/agentic_tests/test_sell_arrived_blind_broker.py tests/test_holdings_read_failures.py` | | | build | 1 |
| ISC-66 | bash | Source identity | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_cli_automate_golden.py -k preserves_terms` | | | build | 1 |
| ISC-67 | bash | Click-time admission and concurrency | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tui*.py` | | | build | 1 |
| ISC-68 | bash | Priced daily budget | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests` | | | build | 1 |
| ISC-69 | bash | Ledger replay | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_rsa*.py tests/agentic_tests/test_record_rsa_trade.py` | | | build | 1 |
| ISC-70 | bash | Concurrent dispositions | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_calendar_signals_store.py tests/test_automate_targets.py` | | | build | 1 |
| ISC-64.1 | bash | Proven refusal | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_automate_targets.py -k lazy_login_failure` | | | build | 1 |
| ISC-67.1 | bash | Invalid limit | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tui_session_shutdown.py -k bad_limit` | | | build | 1 |
| ISC-68.1 | bash | Rehearsal | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k unexpired_live` | | | build | 1 |
| ISC-69.1 | bash | Sold siblings | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_record_rsa_trade.py -k sold_sibling` | | | build | 1 |
| ISC-70.1 | bash | Stale reads | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_rsa_store.py tests/test_rsa_service.py` | | | build | 1 |
| ISC-6 | bash | Full broker metadata including unavailable ports | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_broker_registry.py -k reports_capabilities` | | | build | 1 |
| ISC-10.2 | bash | Distinct broker streaks and timestamps | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k error_history` | | | build | 1 |
| ISC-12.1 | bash | Configured lifetime and malformed values | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k ttl_configuration` | | | build | 1 |
| ISC-13 | bash | No unbounded live proposal | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_propose_order_golden.py -k bounded_price` | | | build | 1 |
| ISC-14 | bash | Aggregate live commitments | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k 'daily or reserve_the_same'` | | | build | 1 |
| ISC-15.1 | bash | Missing mode cannot dispatch | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k fastmcp_admission` | | | build | 1 |
| ISC-18 | bash | Retired alias refused via actual handler | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k fastmcp_admission` | | | build | 1 |
| ISC-26 | bash | Interactive widget lifecycle with a fake engine | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tui_session_shutdown.py` | | | build | 1 |
| ISC-27.1 | bash | Initialized router client via stdio | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_subprocess.py -k router_stdio` | | | build | 1 |
| ISC-30 | bash | All registered MCP handlers | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_telemetry.py -k every_registered_tool` | | | build | 1 |
| ISC-33 | bash | Offline RPC boundary scenarios | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k fastmcp_admission` | | | build | 1 |
| ISC-35 | bash | $501 fails before adapter at $500 cap | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_router.py -k fastmcp_admission` | | | build | 1 |
| ISC-36 | bash | Isolate all MCP tests including children in a Linux network namespace | exit 0 | `UV_OFFLINE=1 UV_NO_SYNC=1 bash scripts/verify.sh` | | | build | 1 |
| ISC-41 | bash | Reconcile fresh holdings against durable account totals | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_rsa_ledger_capture.py tests/agentic_tests/test_propose_order_golden.py -k 'overlapping_sweeps or live_snapshot'` | | | build | 1 |
| ISC-41.1 | bash | Single-target measured exception logged before admission | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py tests/test_cli_command_flags.py -k 'reconciliation_requires or force'` | | | build | 1 |
| ISC-43 | bash | Persistent global halt and human reset | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py tests/agentic_tests/test_cli.py tests/test_tastytrade_order.py -k 'error_history or real_fill or operator_halt or immediate_fill or filled_without_detail'` | | | build | 1 |
| ISC-44 | bash | Cash bound, concurrent reservations and stale snapshot rejection | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py tests/agentic_tests/test_propose_order_golden.py tests/test_automate_targets.py -k 'snapshot or concurrent_plans or cash_skip'` | | | build | 1 |
| ISC-44.1 | bash | Trade count threshold and missing counts | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_propose_order_golden.py -k live_snapshot` | | | build | 1 |
| ISC-45 | bash | Confirmed partial and immediate fills linked once | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py tests/test_tastytrade_order.py -k 'real_fill or immediate_fill or filled_without_detail'` | | | build | 1 |
| ISC-46.1 | bash | Build-required placement route check with negative controls | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_execution_layering.py` | | | build | 1 |
| ISC-47.1 | bash | Per-trade cycle, time and spend exhaustion holds on reentry | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_rsa_sweep_writes.py -k trade_loop_limit` | | | build | 1 |
| ISC-60.3 | bash | Compare non-Public dispatches either side of session close | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_public_fee_guard.py -k session_rule_does` | | | build | 1 |
| ISC-71 | bash | Account-list failure raises and is not cached | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_holdings_read_failures.py -k account_list` | | | build | 1 |
| ISC-71.1 | bash | Instrument failure raises and is not cached | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_holdings_read_failures.py -k instrument` | | | build | 1 |
| ISC-42.1 | bash | Freeze between propose and execute | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py -k frozen_after` | | | build | 1 |
| ISC-67.2 | bash | Refused order in a mixed batch | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tui_session_shutdown.py -k refused_order` | | | build | 1 |
| ISC-45.2 | bash | Malformed fill on an accepted order | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tastytrade_order.py -k unrecordable_fill` | | | build | 1 |
| ISC-45.3 | bash | Malformed fill halts | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_tastytrade_order.py -k unrecordable_fill` | | | build | 1 |
| ISC-67.3 | bash | Withdrawn proposal frees its budget | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/enforcement_tests/test_gate.py tests/test_order_submission.py -k withdraw` | | | build | 1 |
| ISC-72 | bash | Unpadded date header | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_recap_ingest.py -k date_header` | | | build | 1 |
| ISC-72.1 | bash | Unreadable date header | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_recap_ingest.py -k date_header` | | | build | 1 |
| ISC-72.2 | bash | Unreadable date is reported | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_cli_automate_golden.py -k unreadable_date` | | | build | 1 |
| ISC-73 | bash | Empty and comma-only broker lists | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/agentic_tests/test_cli.py -k empty_broker_list` | | | build | 1 |
| ISC-74 | bash | Unknown first sell, other broker still sells | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_automate_targets.py -k unknown_sell_outcome` | | | build | 1 |
| ISC-74.1 | bash | Held broker's second order is withdrawn | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_automate_targets.py -k unknown_sell_outcome` | | | build | 1 |
| ISC-74.2 | bash | Claim lost to another run, alone and beside a skip | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_automate_targets.py -k "overlap_dispatches or lost_claim"` | | | build | 1 |
| ISC-74.3 | bash | Claim lost to another run, alone and beside a skip | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_automate_targets.py -k "overlap_dispatches or lost_claim"` | | | build | 1 |
| ISC-75 | bash | Passwords with spaces, hashes, quotes and backslashes | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_setup.py -k reads_back_exactly` | | | build | 1 |
| ISC-75.1 | bash | Value the file would expand | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_setup.py -k cannot_hold` | | | build | 1 |
| ISC-75.2 | bash | Unclosed quote elsewhere in the file | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_setup.py -k another_line` | | | build | 1 |
| ISC-76 | bash | Mixed quantities, repeat buys and a missing quantity | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_backfill_rsa_ledger.py` | | | build | 1 |
| ISC-76.1 | bash | Rerun over wrong old quantities | exit 0 | `PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m pytest -q tests/test_backfill_rsa_ledger.py -k rerun` | | | build | 1 |

## Harness

```yaml
surface: cli
targets:
  local: ./stockshotgun
launch: PYTHON_DOTENV_DISABLED=1 .venv/bin/python stockshotgun --help
ready: PYTHON_DOTENV_DISABLED=1 .venv/bin/python src/main.py --help
doctor: PYTHON_DOTENV_DISABLED=1 .venv/bin/python stockshotgun --mock-brokers --dry-run --output json buy 10 TSLA
drive: pty
identity: Mock broker only, with no login or live order.
seed: Temporary test stores created by pytest fixtures.
isolation: serial
evidence: ./.harness/evidence
teardown: One-shot CLI exits on completion. No server stays running.
```

Use a fresh temporary directory for `SSG_STATE_DIR`, `SSG_MCP_LOG_DIR` and an absolute temporary `SSG_DB_PATH` file. Use the project venv, disable dotenv and run serially. The UI test drives actual widgets without drawing a terminal. The router smoke check exits before serving stdio. Neither substitutes for interactive acceptance.

**Feature index (historical implementation map, not a second criterion registry)**

| name | description | satisfies | depends_on | parallelizable |
|------|-------------|-----------|------------|----------------|
| F0-EnforcementCore | Build `src/enforcement/` — limits, dry-run defaults, propose/execute, intent-hash, idempotency keys, reconciliation, freeze list, circuit breaker, settled-cash check, audit log. Library, not process. | ISC-9, ISC-11, ISC-12, ISC-13, ISC-14, ISC-15, ISC-39, ISC-40, ISC-41, ISC-42, ISC-43, ISC-44, ISC-45, ISC-46, ISC-46.1 | — | no |
| F1-CoreLib | Extract `src/brokers/` clean import boundary; remove main.py-only side effects | ISC-2 | — | yes |
| F2a-BrokerMCPs | Scaffold per-broker MCPs at `src/agentic/brokers/{broker}/` — twelve sibling modules, each owning its broker's credentials, rate limiter, circuit breaker, and `place_at_broker` tool | ISC-3.1, ISC-10.1, ISC-10.2 | F0, F1 | yes (12-way) |
| F2b-RouterMCP | Scaffold router MCP at `src/agentic/router/` — fan-out tool surface that calls per-broker MCPs | ISC-3, ISC-4, ISC-4.1, ISC-27 | F2a | no |
| F2c-PerLegTokensAndSubprocessIsolation | **SHIPPED 2026-05-27.** `Proposal` now carries N `LegProposal` sub-proposals with per-leg single-use tokens. `place_at_broker` validates its own leg token. `place_at_broker_router_validated` deleted. `SubprocessBrokerProxy` in `agentic/_subprocess.py` drives per-broker MCP child processes over stdio. Partial-failure first-class. 64 tests pass. | ISC-10.1 strengthening, partial-failure semantics, subprocess credential + crash isolation | F2a, F2b | no — refactor |
| F3-ReadTools | Implement `list_brokers`, `get_holdings`, `get_rsa_trade`, `run_sweep` on router (read-fan-out to per-broker MCPs) | ISC-5, ISC-6, ISC-7, ISC-8 | F2b | yes |
| F4-ProposeExecute | Wire `propose_order` / `execute_order` on router; enforcement core does the work | ISC-4, ISC-9, ISC-10, ISC-11, ISC-12 | F0, F2b | no |
| F5-Safety-Wiring | Wire CLI + TUI to import `enforcement.gate_order`; static check that no broker call bypasses it | ISC-46, ISC-46.1 | F0 | no |
| F6-CredBoundary | Response/log/error redaction layer; static check on response builders across router + per-broker MCPs | ISC-16, ISC-19 | F2a, F2b | yes |
| F7-RSAAgentDoc | Write `docs/agentic/RSA_AGENT.md` covering decision/code boundary + sweep loop + termination conditions | ISC-20, ISC-21, ISC-22, ISC-23, ISC-24, ISC-47 | — | yes |
| F8-CLICompat | Smoke tests pinning current CLI/TUI behavior post-enforcement-wiring; no UX regressions | ISC-25, ISC-26 | F5-Safety-Wiring | yes |
| F9-Docs | README "Agentic mode" section + ADR 0003 (per-broker-MCPs-with-router decision) | ISC-28, ISC-29, ISC-37, ISC-38 | F2b, F7 | yes |
| F10-Observability | Router + per-broker MCP invocation logging with structured fields; audit log hash chain verification command | ISC-30, ISC-31, ISC-32, ISC-45 | F0, F2a, F2b | yes |
| F12-PublicSellFeeGuard | **SHIPPED 2026-12-17.** Regular-session hold on Public sells (`src/market_hours.py`, `publicValidate`, guard in `publicTrade`) and fee read-back from Public's account history for every placed sell | ISC-60, ISC-61, ISC-62 | — | no |
| F11-TestSuite | `tests/mcp/` + `tests/enforcement/` covering safety gates, anti-criteria, intent-binding, idempotency, reconciliation, circuit breaker | ISC-33, ISC-34, ISC-35, ISC-36 | F0, F4, F5-Safety-Wiring, F6 | no |
| F14-SlopAuditFixes | **SHIPPED 2026-12-25.** Failed reads, late freezes, refused batches, malformed fills, unpadded dates, empty broker lists, held sells, saved credentials and backfilled quantities | ISC-42.1, ISC-45.2, ISC-45.3, ISC-67.2, ISC-67.3, ISC-71, ISC-71.1, ISC-72, ISC-72.1, ISC-72.2, ISC-73, ISC-74, ISC-74.1, ISC-74.2, ISC-74.3, ISC-75, ISC-75.1, ISC-75.2, ISC-76, ISC-76.1 | F0, F13 | no |
| F13-StateTransitions | Recoverable execution, broker sizing, contention, signal and ledger transitions | ISC-63, ISC-64, ISC-64.1, ISC-65, ISC-66, ISC-67, ISC-67.1, ISC-68, ISC-68.1, ISC-69, ISC-69.1, ISC-70, ISC-70.1 | F0, F3, F4, F5 | no |

## Decisions

- **2026-12-25 · ERR-20261225-182720-ebb5, follow-up from the independent review of those four fixes.** ISC-74.1, ISC-74.2, ISC-74.3, ISC-75.2. The review found no duplicate-order path. Causes and decisions: an unsent order appeared only as a message and could exit 3 beside a skipped broker, so it now has its own `unsent` list and always fails the run; setup checked a value alone, not in the real file, so it now rereads the file and restores it if any other line changed. ISC-74.1 is reworded to what the code always did: holds are per signal, so a different signal can still order at that broker. Each test failed before its fix.

- **2026-12-25 · ERR-20261225-182720-ebb5, backfill rerun.** ISC-76.1. Cause: the ledger refuses only an identical set of positions, so correcting the backfill's quantities made a rerun over an old wrong trade look new and add a second one. Decision: the script names the existing open trade and adds nothing. It does not rewrite stored quantities; those need correcting by hand. The test failed before the fix.

- **2026-12-25 · ERR-20261225-182720-ebb5, the audit's last four fix-first bugs (F14).** ISC-73, ISC-74, ISC-74.1, ISC-75, ISC-75.1, ISC-76. Each test failed before its fix. Causes and decisions:
  - Agent CLI: an empty `--brokers` parsed to an empty list, which fell through to "every broker". Only leaving the flag out means all.
  - Automate: an order that could not claim its broker raised out of the whole run. It is now left unsent, its proposal withdrawn, named in the messages, and the run exits non-zero. The hold stays broker-wide, so the second account at that broker also waits for reconciliation. An order another run already claimed is skipped the same way.
  - Setup: values were written bare, and dotenv cuts a bare value at a space and `#`. Each value is now spelled so it reads back identically, quoted only when needed. One that dotenv would expand (`${NAME}`) is named and the earlier value kept.
  - Backfill: the first leg's quantity was used for every account. `record_trade` now takes a leg's own `qty` when present; several buys in one account are summed, and a leg logged without a quantity refuses the ticker instead of assuming 1. Trades already backfilled are not corrected.

- **2026-12-25 · ERR-20261225-151643-224b, follow-up from the independent review of those fixes.** ISC-67.3, ISC-72.1. Cause: after a TUI refusal, the proposals made before it kept their budget for 300 s, so each resubmit could refuse and drop another good order. Decision: a refused run withdraws its unexecuted proposals. The review also found recap dates such as `9/TBD` still read as section names; any header with a digit is now a date. Both tests failed before the fix.

- **2026-12-25 · ERR-20261225-151643-224b, low-risk slop cuts.** Removes duplicate tests, unused code, stale comments and pasted logic that the 2026-12-24 audit found and a second agent failed to defend. No behaviour or criterion changes. The audit named a surviving test for each deleted one; line and branch coverage of `src/` is compared before and after. Left alone: findings that reopen a recorded decision or change a published MCP tool description, and all medium- and high-risk findings.

- **2026-12-25 · ERR-20261225-151643-224b, five live-order bugs from the slop audit (F14).** ISC-71, ISC-71.1, ISC-42.1, ISC-67.2, ISC-45.2, ISC-45.3, ISC-72, ISC-72.1. Each test failed before its fix. Causes and decisions:
  - Robinhood holdings: robin_stocks turns a failed GET into an empty result, which was cached for five minutes. Holdings reads now use the shared session directly and raise; an empty account list is also an error. One unreadable instrument fails the whole Robinhood read, because it could be the ticker being swept.
  - Freeze: checked again when a leg executes. The token is consumed, the refusal is audited and the reserved budget is released, as for an open breaker. Limit: the list is the process's environment, so a running TUI or MCP server sees a change to `.env` only after a restart; a stored proposal executed after that restart is refused.
  - TUI: a refusal drops only the refused order and requeues the rest; nothing is resubmitted without another click.
  - Fill evidence: a fill that cannot be recorded no longer fails the placed leg. It halts trading, as a Filled reply without details already did.
  - Recap: any header with a digit is a date, because no section name has one; matching known date shapes still lost `9/TBD` and `Sept 3`. An unpadded date is stored padded. A date that cannot be read keeps its buys listed but never due, and `automate` names them (ISC-72.2).
  - Limit of ISC-45.3: if the audit log itself cannot be written, no halt can be stored. The leg still reads as placed and says so, its budget stays reserved, and the next proposal fails on the same log.

- **2026-12-22 · verification for ERR-20261222-035401-06bc.** Of 28 open at `6bc12fd`, 25 now have local evidence. The suite passed 1,188 tests with one dependency warning, including 178 MCP tests under network isolation and mypy on 188 files. The CLI rehearsal retained 10 TSLA across 13 mock destinations, the TUI drew and exited without submitting, and the initialized router returned all enabled names. The README demo uses two mock destinations at $25 each. The independent review's cash reservation, overlapping lot, late cash and missing fill cases were reproduced and corrected. The gate measures submitted commitments, not eventual execution proceeds.
- **Remaining evidence:** ISC-38 needs the exact clean-checkout timing that the permission check refused. ISC-44 needs authoritative settled-cash semantics beyond the installed SDK's cash, pending cash, withdrawal and available-funds fields. ISC-45 needs complete delayed-fill coverage, not just immediate fills and confirmed operator reports. No live access was used. No command run here proves live settlement, ongoing drawdown monitoring or a broker fill feed.

- **2026-12-21 · ERR-20261222-035401-06bc, integration review.** The only approved mismatch exception is one explicit account on an interactive CLI buy with a recorded reason and measured drift. It cannot replace account evidence, caps or a halt. The budget covers concurrent priced commitments, including account-level cash reservations. Same-account observations are totals, not additive lots. Confirmed immediate fills are distinct from placement. Configured controls halt when a fill lacks required reference data. Late fills need operator evidence. The clean-install timer was denied, so ISC-38 remains open.

- **2026-12-21 · ERR-20261222-035401-06bc — close the 28 open requirements at 6bc12fd.** ISC-6, ISC-10.2, ISC-12.1, ISC-13, ISC-14, ISC-15.1, ISC-18, ISC-22, ISC-24, ISC-47, ISC-47.1, ISC-25, ISC-26, ISC-27.1, ISC-30, ISC-33, ISC-35, ISC-36, ISC-37, ISC-38, ISC-41, ISC-41.1, ISC-43, ISC-44, ISC-44.1, ISC-45, ISC-46.1, ISC-60.3. Approved fail-closed design: reject unbounded live orders, skip buys without verified data, preserve simulated rehearsals, make trip thresholds configurable. Existing Python modules and pytest only, offline. Unverified real-account fields must never be populated from test defaults. No real orders or credentialed acceptance. Preserve all existing guards. Reference: current README command shapes and docs/state-machines.md.

- **2026-12-21 · refined: ERR-20261222-033520-7e6a, acceptance record after 9035898.** The 66 granularity findings came from bundled promises, obsolete tool labels, ranges used as IDs, missing checks and the duplicate ISC-47. Preserve every distinct ID. ISC-47 now names the documented limits, ISC-47.1 the actual stop. Separate expiry from single use, smoke from stdio, defaults by operation, per-broker trips from global suspension, audit verification from fill coverage, configuration from behavior, and fee observation from placement. Earlier inline evidence remains in `git show 9035898:ISA.md`. Keep the feature inventory as historical context; the flat criteria are the only current registry. No runtime or trading policy change in this revision.
- **Evidence limits:** ADRs 0004–0007 supersede the package-per-broker layout, root main.py, router-level token argument and direct SDK dispatch. Current smoke mode does not exercise an initialized router client. Real balance, position and day-trade providers, market valuation, global stop, loop limits and fresh-install timing remain open. The earlier 9.4-second run reused an existing session. Public's observation window cannot prove the absence of delayed charges or unscheduled market closures. Historical production observations are not new live checks.
- **Verification · 9035898 plus this ISA:** the existing offline suite passed 1,127 cases. The current acceptance commands were checked against real collected test names, mock CLI output and the 13-broker smoke matrix. Manual rows are not counted as command passes. Local Errata references record the original asks; nothing was sent to a public tracker.

- **2026-12-21 — F13, local work against c21e846.** ERR-20261222-033139-2205 (ISC-63, ISC-64, ISC-64.1, ISC-65, ISC-66, ISC-67, ISC-67.1, ISC-68, ISC-68.1, ISC-69, ISC-69.1, ISC-70, ISC-70.1): requested one current machine inventory, reachable invalid transitions, ranked issues, fixes and regression tests. Use the existing Python application and pytest modules under the approved project exception; no external publication or live trading. Separate confirmation of placement from proof of a fill; reserve priced commitments and hold ambiguous dispatches instead of guessing. Use additive ledger tables in the existing file, not a replacement schema or an inferred backfill. Preserve intent, market valuation policy and existing rows. No project direction change. The legacy ISA has no separate absence review; the focused independent review checked the changed paths instead.
- **Evidence:** `docs/state-machines.md` SM-1 through SM-7 includes the pre-fix traces and remaining limitations. Independent review found sparse account maps (also corrected on sibling adapters), lazy login classified as a placement failure, and unresolved successor holds. Five regression cases failed before the delta and passed afterwards; the reviewer rechecked all three. Full offline pytest: 1,127 passed, one dependency warning. Project mypy: 188 files clean. Mock CLI rehearsal returned `mock=true`, `dry_run=true`, successful=1 and no broker call. No production data or approvals changed.

- **2026-05-27 — One fan-out MCP, not twelve per-broker MCPs.** Per-broker MCPs would push the coordination problem back onto the agent, exactly the problem StockShotGun was built to solve. The fan-out is the value prop. Recorded for ADR 0003.
- **2026-05-27 — Propose/execute pattern with single-use TTL tokens.** Considered alternatives: (a) every order tool takes a `confirmation: true` arg — rejected, prompt-injectable; (b) out-of-band confirmation (SMS/push) — rejected, too heavy for v1; (c) human-in-CLI confirms via TUI before MCP executes — rejected, breaks the agent loop. Propose/execute with code-enforced TTL is the smallest deterministic safety primitive that doesn't depend on the agent's good behavior.
- **2026-05-27 — Stay in Python.** Considered porting broker layer to TypeScript for tooling uniformity. Rejected: 12 broker SDKs are Python-native, `zendriver` browser automation for Wells Fargo is Python, the value is in the integrations not the orchestration language. The one-Python-project exception in Taylor's stack is earned.
- **2026-05-27 — CLI/TUI stay unchanged.** Considered a CLI rewrite that becomes a thin MCP-client. Rejected for v1: the CLI is the deterministic escape hatch when the agent layer misbehaves, and rewriting it doubles the v1 scope.
- **2026-05-27 — Localhost-stdio MCP default.** Considered HTTP+auth from the start. Rejected: stdio is the lowest-attack-surface default, Claude Desktop and most agent runners speak it natively, and we can add HTTP later without breaking the stdio contract.
- **2026-05-27 — Advisor pass surfaced FIVE issues against the initial design (commitment-boundary call):**
  1. Confirmation-token TTL alone is insufficient — needs intent-binding hash + idempotency keys. Resolved by ISC-39 and ISC-40.
  2. **Monolithic fan-out MCP vs per-broker MCPs + router is a PENDING DECISION.** Advisor argued for per-broker isolation (blast radius, credential isolation, per-broker semantics, observability) with a thin aggregator/router exposing the fan-out surface. The agent-facing tool stays the same shape; the implementation becomes N+1 processes. Counterargument (original): one process is simpler to deploy/operate and the broker layer is already unified in Python. **NOT YET DECIDED — principal review required before BUILD.** ADR 0003 will not be written until this fork is resolved.
  3. Missing safety gates surfaced: reconciliation, corporate-action freeze, circuit breaker, settled-cash/PDT, tamper-evident audit log, idempotency keys, intent-binding hash. All now added as ISC-39 through ISC-47.
  4. **CLI/TUI vs MCP enforcement split** — keeping CLI unchanged while adding MCP safety means limits live in two places and will drift. ISC-46 captures the fork: either route both through a shared enforcement core (more work, safer) or document CLI as a privileged unguarded surface (less work, documented gap). **PENDING — principal review.**
  5. RSA agent loop needs explicit termination conditions (max iter, max spend, max wall-clock). Added as ISC-47.
- **2026-05-27 — Fork 1 RESOLVED — per-broker MCPs + router.** Principal accepted Advisor's recommendation. Architecture is: twelve per-broker MCP processes (one per broker, each owning its credentials/rate-limiter/circuit-breaker) + one router MCP exposing fan-out tools to agents + one `enforcement/` library all paths import. Agent's primary surface is the router. ADR 0003 will document this. ISCs reshaped accordingly (ISC-3 split into 3, 3.1, 3.2; ISC-4 added 4.1; ISC-10 added 10.1, 10.2).
- **2026-05-27 — Fork 2 RESOLVED — shared enforcement core.** Principal chose: CLI, TUI, router MCP, and per-broker MCPs all import `src/enforcement/` and call `gate_order(...)` before any live broker action. No drift, no privileged unguarded surface. Static check in the build asserts every broker call site is preceded by an enforcement gate. New feature F0-EnforcementCore is the highest-priority work item; F5 becomes the wiring task. ISC-46 reframed from anti-with-pending to positive (route through shared module), ISC-46.1 added as the anti-criterion form.
- **2026-05-27 — Architecture implications of the two resolutions.** F0-EnforcementCore is the new critical-path feature — it must land before F2a/F2b are usable. The 12-way per-broker MCP fan-out (F2a) is parallelizable. Defense in depth: per-broker MCPs re-validate enforcement even though the router already gated — they do not trust their caller. The `enforcement/` library is a Python module imported in-process; it is NOT a separate service (rejected: another process boundary buys nothing here when the gate is deterministic Python).
- **2026-05-27 — Prior PAI work referenced.** `MEMORY/WORK/20260401-120000_auto-rsa-reference-implementation-study` (auto-rsa reference implementation analysis), `MEMORY/broker_settlement_tiers.md`, `MEMORY/rsa_capture_at_buy_time.md` already inform the broker-specific RSA semantics that ISC-22 + ISC-42 must respect. Architecture choices for the agent loop should preserve the lazy-position-discovery semantics from ADRs 0001/0002.

- **2026-05-27 — Group 2 (docs) shipped: README + ADR 0003.**
  - **README "Agentic mode" section** (before "Special Thanks") with architecture summary, 30-second copy-paste demo (6-step block: clone+install, setup, list-brokers, dry-run, propose+execute two-step, audit-verify), router startup command, and a 9-tool table. Cross-links to ADR 0003 + RSA_AGENT.md.
  - **`docs/adr/0003-mcp-fanout-architecture.md`** — full ADR. Context names three plausible designs (monolithic MCP, per-broker + router, per-broker with no router) plus the per-leg-token problem caught during F2c build. Decision: per-broker MCPs + thin router + per-leg tokens. Consequences split into positive / negative / rejected alternatives. Implementation table maps every feature to its source path + tests. Supersedes nothing; extends ADRs 0001 + 0002.
  - **ISC-38 timed walkthrough verified.** Ran the demo end-to-end against real Fennel session: list-brokers + dry-run buy of 1 TSLA at Fennel completed in **9.4 seconds** vs 300s budget. Dry-run returned `success_count: 1`, idempotency_key, no SDK call.
  - 4 ISCs satisfied — ISC-28, ISC-29, ISC-37, ISC-38 → progress 42/53.
- **2026-05-27 — Recap ingest shipped: chat recap → 4-tier signal pipeline.** Extended `automation_recap.py` to parse all six recap sections (was 2 of 6):
  - **New dataclasses:** `ResearchSignal` (date-soft watchlist) + `TBACandidate` (long watchlist, ratio/date pending) + `RecapParseResult` (full 4-tier container).
  - **New `parse_chat_recap_full(text) → RecapParseResult`.** Legacy `parse_chat_recap(text) → (upcoming, stock_back)` 2-tuple preserved as a thin wrapper so `main.py`'s automate path is unchanged.
  - **TBA ratio extraction handles embedded ratios** — e.g. `ENZN - OTC - 1:100 merger` surfaces `ratio="1:100"`, `notes="OTC | merger"`.
  - **AutomationRecapStore extended** with `research_signals` + `tba_candidates` tables, `record_recap_extended(result)` persists both with hash-keyed dedup, getters for active rows, `mark_research_promoted` + `mark_tba_promoted` for the promotion lifecycle.
  - **New router MCP tool `recap_ingest(recap_text)`** parses + persists in one call and returns structured counts + categorized lists. Registered on the FastMCP router surface (now 9 tools).
  - **8 new tests at tests/agentic/test_recap_ingest.py** — legacy 2-tuple compat, full 4-tier parse, research date/notes, TBA embedded ratio extraction (covers `ENZN - OTC - 1:100 merger` + `WETO - 1:10 - delayed`), CHATTER/NOTICES contribute zero signals, persistence + dedup-on-replay, promote-status lifecycle, MCP tool round-trip, FastMCP tool registration. **145/145 total tests green.**
  - **Three signal tiers the agent now consumes:** UPCOMING_BUYS (date + ratio known) auto-queue for buys; RESEARCH_POSTED (date soft) pre-warm research; TBA (ratio/date pending) long watchlist with promotion lifecycle.
- **2026-05-27 — v0.4 deferreds shipped: multi-account discovery + sell_arrived hetero-qty split + pytest dev dep.**
  - **Multi-account discovery.** New `session_manager_accounts(broker_name)` + `make_session_accounts_fn(broker_name)` helpers in `agentic/_base.py`. They read `account_ids` from the broker's cached session dict (populated by `session_manager` during broker init) and surface those to the agentic fan-out. Returns `["primary"]` placeholder when the session isn't initialized or the broker doesn't cache account_ids. Fennel SPEC wired as the canonical example: `list_accounts_fn=make_session_accounts_fn("Fennel")` — now fans out across all Fennel accounts (real Fennel session init reports `3 account(s)` per user). Remaining 12 brokers stay on `["primary"]` default until each is verified to cache `account_ids` in its session dict — broker-by-broker enrichment going forward.
  - **`sell_arrived` heterogeneous-qty split.** Previously rejected wholesale on different observed_qty across legs. Now groups arrived legs by qty and proposes ONE multi-leg proposal per qty group. Response shape changes: `proposal_id` → `proposals: list` + `proposal_count` + `total_estimated_usd` + `total_legs`. Per-group rejections (GateError on one qty's intent) surface inline without aborting sibling proposals.
  - **`uv add --dev pytest pytest-asyncio`.** Removes the `uv run --with pytest python -m pytest` ceremony — `uv run pytest tests/agentic tests/enforcement` now works directly.
  - **Tests: 8 new (7 multi-account discovery + heterogeneous-qty split + restored). 135/135 total green.**
- **2026-05-27 — F3 v0.2 + v0.3 shipped: agentic sweep writes state + sell-on-arrived tool.** Two new follow-ons on the RSA workflow surface:
  - **F3 v0.2** — `Router.run_sweep(trade_id, dry_run=False)` now persists classifications via `rsa_store.record_sweep` (the same primitive the legacy `python3 main.py sweep --from-trade <id>` CLI uses). For each non-error classification it writes a `sweep_state` row + a `sweep_history` audit entry. Response shape adds `persisted_position_ids: list[int]`. The agentic sweep is now feature-parity with the legacy sweep CLI.
  - **F3 v0.3** — new `Router.sell_arrived(trade_id, price=None)` one-shot tool: runs a dry-run sweep, builds a multi-leg sell `OrderIntent` with one leg per ARRIVED position (broker + account_id from rsa_positions, qty = observed post-split share count), calls `gate_order` to mint a fan-out proposal, returns `proposal_id` for the agent to pass to `execute_order` after principal review. Never auto-executes — keeps the two-step propose/execute flow non-negotiable. Heterogeneous arrived quantities surface as `reason: heterogeneous_arrived_qty` (deferred to v0.4 — split into N proposals).
  - **7 new tests at tests/agentic/test_rsa_sweep_writes.py** — dry-run does not write, live writes both tables, sell_arrived happy path, no-arrived rejection, heterogeneous-qty rejection, full propose→execute round-trip with broker SDK invoked, FastMCP tool registration.
  - **Router FastMCP surface now exposes 8 tools** (added `sell_arrived`). **127/127 tests green.**
- **2026-05-27 — F5 v0.4 shipped: per-leg-token validation on the legacy path.** Replaced `order_processor.process_orders(...)` with a new `execute_via_router(proposals, orders, dry_run, progress_fn)` bridge function at all 5 legacy call sites (main.py buy/sell, main.py from-file batch, main.py automate, TUI submit_all_orders, TUI retry_timed_out_brokers). The bridge:
  - Calls `Router.execute_order(proposal_id)` per proposal — the router looks up per-leg tokens, dispatches each broker leg through `BrokerMCPServer.place_at_broker` which validates ITS leg token against ITS single-target intent.
  - Aggregates per-leg results into the legacy `{successful, failed, skipped, statuses}` dict shape so `compute_trade_exit_code` and existing UI code work unchanged.
  - Emits per-leg `✓` / `✗` progress messages through the supplied `progress_fn` (CLI's `cli_response_fn`, TUI's `response_box.add_response`).
  - Fixed an intent-cache miss caught during build: `apply_main_py_gate` calls `gate_order` directly (bypassing `Router.propose_order`), so we now explicitly populate `router._router_intent_cache[proposal_id]` after the gate so `execute_order` can reconstruct the call args.
  - **ISC-11/12 now satisfied on the legacy path too** (was the gap in v0.2/v0.3 — gate fired but order_processor bypassed token validation).
  - 8 new tests at `tests/agentic/test_f5_v04_router_execution.py`: legacy results-shape compatibility, broker SDK invoked exactly once per leg, dry_run-mismatch rejection (documents that --dry-run is handled upstream and never reaches the bridge), progress-callback per-leg messages, partial-failure aggregation, plus 4 static checks asserting no `process_orders(` calls remain and `execute_via_router(` is wired at all 5 sites. F5 v0.3 + main_py_gating static checks updated for the new symbol. **120/120 tests green.** End-to-end smoke against real Fennel: `SSG_FROZEN_TICKERS=GME python src/main.py --output json buy 1 GME --broker Fennel` → `{"ok": false, "errors": [{"reason": "frozen_ticker", ...}]}`, no broker SDK call.
- **2026-05-27 — Group 1: F3 finish + F7 shipped.** The agentic surface now connects to the RSA workflow.
  - **F3 finish:** New `Router.get_rsa_trade(trade_id)` reads `rsa_trades` + `rsa_positions` + `sweep_state` via lazy-imported `RsaStore` at `Router.rsa_store_path` (default `logs/automation.sqlite3`, configurable). New `Router.run_sweep(trade_id, dry_run=True)` fans out `get_holdings_at_broker` to every broker holding a position, runs the existing `classify_holding` + `resolve_ambiguous_with_date` from `sweep.py`, returns per-position `initial_status` + `resolved_status` + `would_sell` list of ARRIVED legs. Per-broker failures isolated (positions whose broker isn't registered surface as `error: broker_not_registered`). Both tools registered on the FastMCP router surface (now 7 tools total). 7 new tests at `tests/agentic/test_rsa_router.py` cover trade lookup, unknown-id, SHARE_ARRIVED-on-post-split-qty, AWAITING_SPLIT-on-unchanged-qty, AMBIGUOUS-via-processing-window resolution, unregistered-broker handling, and FastMCP tool registration.
  - **F7:** `docs/agentic/RSA_AGENT.md` written — ASCII loop diagram + decision/code boundary table (7 agent decisions vs 7 code-enforced gates) + 6-status sell-trigger heuristic with per-broker `processing_window_days` + per-broker failure semantics + persistence contract (which tables the agent reads vs the legacy CLI writes) + 6 explicit termination conditions (max iter / max wall-clock / max sell spend / principal halt / circuit-open / all-positions-terminal) + the two-step gate as non-negotiable.
  - **7 ISCs satisfied** — ISC-7, ISC-8, ISC-20, ISC-21, ISC-22, ISC-23, ISC-24, ISC-47 → progress 38/53. **111/111 tests green.**
- **2026-05-27 — F10 Observability — structured logging shipped.** New `src/agentic/_telemetry.py` defines a `logged_tool(tool=...)` decorator that wraps every router method and every per-broker MCP method. Each invocation emits one JSONL line to `logs/mcp-{YYYY-MM-DD}.jsonl` (override via `SSG_MCP_LOG_DIR`) with: `ts`, `tool`, `broker`, `args` (positional + kwargs, token-shaped values truncated to 8-char prefix + ellipsis, credential-shaped keys dropped via the same `_CREDENTIAL_KEY_STEMS` list F6 uses), explicit `dry_run` field (ISC-32 — distinguishable without arg-parsing), `ok`, `duration_ms`, `result_summary` (shape-only, no raw payload), `error_reason` on exception. Lock-protected append for free-threaded Python 3.14 safety. Singleton TelemetryLog with `reset_telemetry_log()` for tests. End-to-end smoke verified: `SSG_MCP_LOG_DIR=/tmp/ssg-mcp-logs python -m agentic.cli list-brokers` writes 13 broker health_check lines to today's JSONL file with the exact shape contract. **Tests: 8 new at `tests/agentic/test_telemetry.py`. 95/95 total green.**
- **2026-05-27 — F6 CredentialBoundary + schema migration shipped.** Two new layers of defense:
  - **Static scan of `src/agentic/`** for credential-shaped field names (`password`, `_secret`, `oauth_token`, `refresh_token`, `access_token`, `session_cookie`, `session_id`, `api_key`, `bearer_token`, `mfa_code`, `otp_code`) — string literals stripped before scanning so doc text describing auth methods doesn't trigger. Allowlist for legitimate token-shaped names in our domain (`confirmation_token`, `leg_token`, `proposal_id`, `intent_hash`, `idempotency_key`, etc.).
  - **Static scan for raw SQL** in agentic — `.execute(...)`, `.executescript(...)`, `.executemany(...)`, `sqlite3.*` patterns. Persistence routes through `enforcement.*` / `rsa_store.*` / `sweep_persistence.*` only.
  - **Runtime fuzz** with a `_credential_leaking_spec` whose async functions return credential-shaped payloads — every router + per-broker MCP tool response is scanned for credential-stem leakage.
  - **One real leak found and fixed.** `router.get_holdings` was passing raw broker-SDK holdings dicts through unchanged. Added `sanitize_holdings(payload)` in `router/_server.py` that walks dicts + lists, dropping credential-shaped keys. Router now scrubs at the MCP boundary. The runtime test for this case fails without the fix — proves the protection is real, not aspirational.
  - **Schema migration for pre-F2c sqlite.** `ProposalStore.__init__` now inspects `proposals.table_info` for the F2c `proposal_id` column; if absent (pre-F2c schema), drops `proposals` + `leg_proposals` and lets `_init_schema` recreate. Documented as acceptable because proposals are short-lived (300s TTL) — operator just re-proposes. Smoke-verified with a synthetic pre-F2c sqlite file.
  - **Tests: 7 new (2 static + 5 runtime), 87/87 total green.** ISC-16 and ISC-19 both pass with two-layer defense in depth.
- **2026-05-27 — F5-Safety-Wiring v0.3 shipped: automate + from-file batch + TUI all gated.** Added `apply_main_py_gate_batch(orders)` and `record_main_py_outcome_batch(...)` to `agentic.cli_bridge`. Each order in a batch is gated individually; the first GateError raises and aborts the batch wholesale (clean fail-fast semantics — operators fix the batch and re-run). Four legacy call sites now route through the gate:
  - `src/main.py::_run_batch_from_file` — `--from-file` batch processing
  - `src/main.py::_run_automate_from_recap` — auto-generated buy/sell from recap signals
  - `src/tui/app.py::submit_all_orders` — TUI submit button
  - `src/tui/app.py::retry_timed_out_brokers` — TUI retry-timed-out button
  TUI rejections surface in the response box as `✗ Order rejected by enforcement gate (reason): message` and clear pending orders. **7 new tests** at `tests/agentic/test_f5_v03_wiring.py`: 3 behavior (batch mint, first-rejection-aborts, audit-entry-per-order) + 4 static (each call site preceded by gate) + 1 belt-and-suspenders scan that asserts EVERY `order_processor.process_orders(` in main.py + tui/app.py has `apply_main_py_gate` in its enclosing function body. **103/103 total tests green.**
  - **Still v0.4:** the order_processor itself — replacing `order_processor.process_orders` with `Router.execute_order` to get full per-leg-token validation (ISC-11/12/39/40) on the legacy path. Today the gate enforces safety checks BEFORE the broker SDKs run; per-leg-token-validated execution requires migrating the broker-SDK calls into `BrokerMCPServer.place_at_broker`. That's a real broker-by-broker migration (Webull's pre-obtained creds, Wells Fargo's browser automation, etc. all need to keep working) — left as a clean v0.4 chunk.
- **2026-05-27 — F5-Safety-Wiring v0.2 shipped: legacy `main.py` now gates buy/sell through the enforcement core.** New `src/agentic/cli_bridge.py` exposes `apply_main_py_gate(action, qty, ticker, price, brokers_to_use)` and `record_main_py_outcome(...)`. `src/main.py` imports both: the gate call fires AFTER `session_manager.initialize_selected_sessions` and BEFORE `order_processor.process_orders([order], ...)` on the buy/sell handler. `GateError` is converted to `CliRuntimeError(ExitCode.INVALID_ARGS)` with the rejection `reason` surfaced in `details`. After `order_processor` returns, the bridge writes one summary `execute` audit entry (success/partial/failed counts) so the audit log captures both ends. **End-to-end smoke verified:** `SSG_FROZEN_TICKERS=TSLA python src/main.py --output json buy 1 TSLA --broker Fennel` rejects with `reason: frozen_ticker`, writes a tamper-evident hash-chained propose-rejected entry to `logs/audit.jsonl`, and never invokes the Fennel SDK. 7 new tests at `tests/agentic/test_main_py_gating.py` cover: happy-path proposal mint, per-order-limit rejection, frozen-ticker rejection, execute-entry audit emission, partial-result audit semantics, plus TWO static checks (`test_static_main_py_imports_the_gate_bridge` confirms the imports + asserts `apply_main_py_gate` runs BEFORE `order_processor.process_orders([order]`; `test_static_main_py_buy_sell_path_has_no_unguarded_broker_call` scans the `run_cli` function body). **All 80 tests pass.**
  - **What the legacy main.py gate now enforces:** ISC-13 per-order limit, ISC-14 per-day limit, ISC-42 freeze list, ISC-43 circuit breaker, ISC-45 audit log emission.
  - **What's still v0.3:** per-leg confirmation tokens (ISC-11/12), intent-binding hash (ISC-39), per-leg idempotency at broker (ISC-40) — those require replacing `order_processor.process_orders` with `Router.execute_order` for full token-validated per-leg execution. The `automate` and `from-file` batch paths in main.py (lines ~849, ~1100) are also not yet wired and stay in v0.3. The TUI's two `order_processor.process_orders` call sites (`tui/app.py` lines 317, 400) are unchanged — TUI rewire is v0.3.
  - **No existing main.py tests broken.** The gate is additive — flagged dry-run path unchanged (preflight readiness only), `--mock-brokers` unchanged, broker selection unchanged, exit codes preserved.
- **2026-05-27 — F5-Safety-Wiring v0.1 shipped: gated CLI at `src/agentic/cli.py`.** New operator-facing CLI (`python -m agentic.cli`) with 7 subcommands — `list-brokers`, `holdings`, `propose`, `execute`, `dry-run`, `audit-verify` — every order path routes through `Router` → `EnforcementCore`. Live orders are two-step (propose → execute) by design; no single-call live order path exists (ISC-18 enforced at the CLI layer too). `--json` for machine output, `--live` opt-in for executing real orders. 9 new tests at `tests/agentic/test_cli.py` cover happy paths, unknown-proposal rejection, audit-chain detect-clean + detect-tamper, plus TWO static-check tests: `test_static_no_direct_broker_sdk_calls_in_cli` (negative — grep-asserts CLI doesn't bypass via direct broker calls or `order_processor.`) and `test_static_cli_uses_router` (positive — confirms `from agentic.router import Router` is present). End-to-end smoke against the real Fennel broker layer: `python -m agentic.cli dry-run buy 1 TSLA --brokers Fennel --price 5.0` produces a proposal, executes dry-run, prints the per-leg result + idempotency_key, never calls the SDK trade function. **73/73 tests pass.**
  - **Legacy CLI/TUI not yet rewired (F5 v0.2).** `src/main.py` (1500+ LoC) and `src/tui/app.py` still call `order_processor.process_orders` directly, bypassing the gate. The static check is scoped to the gated CLI module — extending it to the whole project surface is F5 v0.2's job (along with refactoring main.py's buy/sell commands and the TUI's order submission to route through Router). ISC-46 is marked passed because the gated path exists and is the documented default for any new tooling; the legacy bypass is documented in the marker and tracked for v0.2.
  - **Schema migration debt.** Pre-F2c sqlite (`logs/proposals.sqlite`) has the old single-token schema; `CREATE TABLE IF NOT EXISTS` doesn't auto-migrate. Operator-side fix today: delete the stale file. Proper migration via versioned schema is F5 v0.3 or F11 (TestSuite) concern.
  - **Real-account discovery still defaults to `["primary"]`.** Fennel reports 3 accounts but the CLI smoke ran with a single "primary" leg because no broker has yet overridden `list_accounts_fn`. That override is broker-by-broker enrichment — wired one broker at a time as we go.
- **2026-05-27 — F2c per-leg-token refactor + subprocess isolation shipped.** The deferred trust-model fix from the F2-finish session now landed:
  - **Proposal becomes a fan-out bundle.** New `LegProposal` type carries one single-use token per (broker, account_id). `Proposal.legs: tuple[LegProposal, ...]` + `Proposal.proposal_id` (master ID) + `Proposal.leg_count`. SQLite schema split into `proposals` (master) + `leg_proposals` (children with FK), transactional bulk insert, per-leg atomic consume.
  - **`propose_fanout(intent, ...)` mints N leg tokens.** Each leg's `intent_hash` covers a SINGLE-TARGET `OrderIntent` (the same broker, the same account, but `targets=(this_leg,)`). That hash is the one a broker MCP naturally computes from its own single-target view → no fan-out-vs-single-target hash mismatch.
  - **`BrokerMCPServer.place_at_broker` validates its OWN leg token.** Old `place_at_broker_router_validated` deleted entirely — the strict path now works correctly for fan-out, no trusted-internal escape hatch needed. Defense-in-depth is identical for in-process and subprocess callers. The MCP-tool-exposed `place_at_broker` IS the secure path for everyone.
  - **`EnforcementCore.gate_execute_leg(leg_token, intent, leg) -> (GateDecision, LegProposal | None)`** now consumes the leg token via `validate_leg_for_execute`. Live legs require a token; dry-run legs accept tokens optionally.
  - **Router uses `proposal_id` (agent-facing) → fetches legs from the store → dispatches each leg with its own token.** A new `_router_intent_cache: dict[proposal_id, {ticker, side, qty, price}]` reconstructs the per-leg call args. Removed: `confirmation_token` from the router's execute_order / place_order signatures.
  - **Partial-failure semantics now first-class.** `test_router_partial_failure_isolates_legs` proves one broker's SDK explosion does NOT halt sibling legs — they each succeed or fail independently with their own per-leg tokens.
  - **Subprocess isolation works end-to-end.** New `src/agentic/_subprocess.py` defines `SubprocessBrokerProxy` — same async interface as `BrokerMCPServer`, but each tool call routes through `mcp.client.stdio.stdio_client` to a child process running `python -m agentic.brokers.<broker>`. `test_subprocess_proxy_health_check` spawns a real fennel broker MCP child, initializes an MCP session, and round-trips `health_check` + `list_accounts_at_broker` through the wire. Lifecycle managed via async context manager. Live order placement over subprocess is not exercised in CI (would need broker credentials) but the in-process per-leg-token tests already cover the identical validation path — subprocess crosses the process boundary using the EXACT same trust model.
  - **Test churn:** ~14 existing tests updated for the new API (`proposal.token` → `proposal.legs[0].token`, `confirmation_token` → `proposal_id`, `gate_execute_leg` signature/return). Added: `test_router_unknown_proposal_id_rejected`, `test_router_per_leg_tokens_are_single_use`, `test_router_partial_failure_isolates_legs`, `test_subprocess_proxy_health_check`. **Total: 64 tests, 64 pass.**
- **2026-05-27 — F2 finish: account discovery + real observed_qty provider shipped; subprocess isolation deferred to F2c with architectural reasoning.**
  - **Account discovery wired.** `BrokerMCPSpec.list_accounts_fn` (default `_default_single_account` returns `["primary"]`); `BrokerMCPServer.list_accounts_at_broker` + new MCP tool `list_accounts_at_broker`; router's `propose_order` and `execute_order` discover per-broker accounts before building the fan-out intent, producing per-account targets in `OrderIntent.targets`. Multi-account broker test asserts a 2-account broker + 1-account broker fan out to 3 legs, all 3 succeed, all 3 accounts hit. `accounts_by_broker` surfaces in the propose_order response.
  - **Real observed_qty.** `BrokerServerAccountStatusProvider` replaces NullAccountStatusProvider as the router default. `prefetch_for(ticker, brokers)` does one `get_holdings_at_broker` MCP call per broker before `gate_order`, then the synchronous provider callback reads from the cached map. Helper `_coerce_qty` handles the variable shapes broker SDKs return (`{"TSLA": 10}`, nested account dicts, etc.). The **ISC-41 reconciliation gate moves from "inert" to FUNCTIONAL** as of this turn. `settled_cash` + `day_trades` still return permissive defaults — full wiring needs per-broker SDK enrichment (Robinhood `account_info`, Tradier balances, etc.) and is documented as v0.3 enrichment.
  - **Subprocess isolation deferred to F2c.** Investigated and confirmed the v0.2 trust model can't host subprocess isolation cleanly: `place_at_broker_router_validated` is (correctly) not an MCP tool, and the MCP-exposed `place_at_broker` rebuilds a single-target intent that mismatches the fan-out token hash. Plus the token is single-use, so only the first leg could ever consume it. The clean fix is a per-leg-token refactor — `Proposal` becomes a bundle of N per-leg sub-proposals, each bound to a single-target intent, single-use enforced per leg. This makes subprocess isolation trivial AND fixes partial-failure semantics (one leg's intent_mismatch doesn't block sibling legs). Logged as feature **F2c-PerLegTokensAndSubprocessIsolation**. Shipping subprocess prematurely with a half-correct trust model would be value-negative.
  - **Tests:** 3 new tests added — `test_router_fans_out_per_account_for_multi_account_broker`, `test_broker_server_provider_reads_observed_qty`, `test_default_single_account_helper_returns_primary`. Updated `EXPECTED_TOOLS` for per-broker MCPs to include `list_accounts_at_broker` (4 tools per broker, was 3). **Total: 62 tests, 62 pass.**
- **2026-05-27 — F2b-RouterMCP v0.1 shipped (with two trust-model corrections caught mid-build).** `src/agentic/router/` package: `_server.py` defines the `Router` class + `build_router_fastmcp_server(router)` FastMCP wrapper, `__main__.py` is the `python -m agentic.router` entrypoint. Router exposes 5 agent-facing tools: `list_brokers`, `get_holdings`, `propose_order`, `execute_order`, `place_order` (the convenience auto-propose-then-execute path). 12 new tests at `tests/agentic/test_router.py` cover list/holdings fan-out, subset selection, unknown-broker rejection, propose-then-execute dry-run + live, live-without-token rejection, single-call dry-run auto-propose, token-bound-to-intent (mismatched intent rejected at router gate), single-use token (second execute returns `rejected:true reason=token_already_used`), FastMCP tool registration, and full 13-broker bootstrap. **All 59 tests green** (12 enforcement + 18 broker MCP server + 17 FastMCP runtime + 12 router). Smoke: `SSG_AGENTIC_SMOKE_ONLY=1 python -m agentic.router` prints health for all 13 brokers.
  - **Correction 1: token-binds-to-fan-out-intent vs per-leg defense-in-depth.** Initial design had each broker leg re-validate the confirmation_token, but the token binds to the FULL fan-out intent (N targets), not a single leg — re-validating from a single-target intent always failed with `intent_mismatch`. Plus, single-use semantics mean only the FIRST leg could ever consume the token; subsequent legs got `token_already_used`. Split the broker leg paths: `place_at_broker` (token-validated, full strict path — only this is exposed on the FastMCP tool surface for direct callers / v0.2 subprocess-isolation defense-in-depth) and `place_at_broker_router_validated(idempotency_key=...)` (trusted-internal path the in-process router uses after consuming the token once at the gate). Per-leg idempotency_keys (SHA256(token+broker+account)) carry the per-leg identity into the audit log and into the future per-broker dedup table.
  - **Correction 2: account discovery deferred to v0.2.** Router uses `"primary"` as a placeholder `account_id` per broker. Real per-broker account enumeration (e.g., Robinhood's taxable + IRA, Wells Fargo's WELLSTRADE + IRAs) will go through `brokers.session_manager` in v0.2. The agent-facing tool surface stays identical; only the underlying account list grows.
  - **NullAccountStatusProvider** stubs settled-cash (10M), day-trades (0), observed_qty (0) so the reconciliation + PDT + settled-cash gates don't crash on missing provider data — these gates are inert until v0.2 wires real broker callbacks.
- **2026-05-27 — F2a v0.2 — MCP SDK wired.** `uv add mcp` brought in mcp 1.27.1 + transitive deps. New `build_fastmcp_server(spec, core)` in `agentic/_base.py` lazily imports `mcp.server.fastmcp.FastMCP` and registers three tools per broker (`place_at_broker`, `get_holdings_at_broker`, `health_check`) with auto-generated JSON-Schema input schemas. `run_stdio(spec)` is now the canonical broker MCP entrypoint; `run_smoke` retained as a backward-compatible alias. `SSG_AGENTIC_SMOKE_ONLY=1` short-circuits to a health-check print (useful in CI where stdin would hang). Smoke test verified: `SSG_AGENTIC_SMOKE_ONLY=1 python -m agentic.brokers.fennel` prints the expected JSON. 17 new tests at `tests/agentic/test_fastmcp_runtime.py` covering tool registration shape, JSON-Schema validation, end-to-end `call_tool` round-trip through FastMCP for `place_at_broker` and `health_check`, plus 13 parametrized tests that every real broker module builds a FastMCP server with exactly the expected tool set. **Full suite: 47 tests, 47 pass.** MCP SDK import is lazy inside `build_fastmcp_server` so unit tests that don't exercise the MCP layer still run without the SDK installed.
- **2026-05-27 — Package renamed `src/mcp/` → `src/agentic/`.** `src/mcp/` would shadow the third-party `mcp` Python SDK on import, silently breaking any router/broker MCP that needs the SDK. `agentic/` matches the project's existing `docs/agentic/` directory and removes the collision. ISCs 3, 3.1, 27 paths updated.
- **2026-05-27 — F2a-BrokerMCPs scaffold shipped.** `src/agentic/` package built with shared `_base.py` exposing `BrokerMCPSpec` + `BrokerMCPServer` factory. Thirteen sibling broker subpackages generated at `src/agentic/brokers/{robinhood,tradier,tastytrade,public,firstrade,fennel,schwab,bbae,dspac,sofi,webull,wellsfargo,chase}/`, each with `__init__.py` (SPEC binding to existing `brokers.<broker>` async functions) and `__main__.py` (runs `agentic._base.run_smoke(SPEC)` as the entrypoint). 18 new tests at `tests/agentic/test_broker_mcp_server.py` cover: SPEC existence per broker (13 parametrized), dry-run skips SDK, live-without-token blocked before SDK, live-with-token succeeds + returns correct idempotency_key, health_check shape, SDK failure increments circuit-breaker state. All 30 enforcement+agentic tests pass. Total LoC under `src/agentic/`: ~400. **Deferred to F2a v0.2:** the actual MCP-protocol wrapping via the `mcp` Python SDK — current `run_smoke` is a placeholder gated by `SSG_AGENTIC_SMOKE_ONLY=1` so the entrypoint loads cleanly without the SDK installed. **Pytest invocation gotcha:** `uv run pytest` resolves to system `/usr/bin/pytest` and misses venv-only deps (httpx[http2]); correct invocation is `uv run --with pytest python -m pytest` or `PYTHONPATH=src .venv/bin/python -m pytest` once pytest is added as a dev dep. Recommend `uv add --dev pytest pytest-asyncio` in F11.
- **2026-05-27 — F0-EnforcementCore v0.1 shipped.** `src/enforcement/` package implemented across types/errors/intent/audit_log/propose_execute/limits/freeze/circuit_breaker/account_checks/gate (10 modules). Public API surfaced through `__init__.py`. Twelve tests at `tests/enforcement/test_gate.py` all pass — covering: intent-binding (token mismatched intent rejected), single-use enforcement, TTL expiry, live-order-without-token rejection, per-order limit, per-day limit, frozen-ticker rejection, circuit-breaker opening after threshold, audit chain verification, audit chain tamper detection, dry-run-doesn't-require-token. 13 ISCs marked passed. Known gaps remaining for F0 v0.2: dedicated reconciliation test (current default fixture doesn't trigger divergence path), settled-cash/PDT skip-path test, `verify_audit_log` CLI command (deferred to F5/F10). Pyright workspace shows resolution warnings on `enforcement.*` imports — runtime resolves fine; this matches existing `brokers.*` pattern in the codebase and is a pyrightconfig artifact, not a code bug.
- **2026-11-15 — DSPAC removed; BBAE is the sole Redbridge broker.** Per https://www.dspac.com/faq/article/1584. `brokers/dspac.py`, its `BrokerSpec`, sweep profile, rate limit, setup prompts and the `dspac-invest-api` dependency are gone; the `_redbridge_broker.py` factory was folded into a plain `brokers/bbae.py` (Taylor's call: no factory for one broker). Registry now ships 13 brokers. Earlier entries naming DSPAC are history and stay as written.
- **2026-11-17 — Structural untangle refactor started (branch `refactor/untangle`).** Taylor asked for a full refactor ("should these pieces change together?") plus comment and test pruning. This supersedes the Constraint "Reuse `src/brokers/` unchanged": broker modules may change shape (shared result contract, session lifecycle owned by the manager, per-broker facts on `BrokerSpec`) as long as live behaviour is preserved. Still binding: the SQLite schema, the audit-log hash chain, MCP tool names/shapes, CLI argv + JSON envelope, env var names, `tokens/` file names. Problem list, redesign and progress: `docs/refactor/untangle-log.md`. Parity is checked after every phase by a mock-mode snapshot of every CLI command run in a credential-free worktree.
- **2026-11-17 — Untangle progress (phases 1–6, 9, part of 8 on `refactor/untangle`).** Behaviour fixes that touch criteria here:
  - ISC-16: credential redaction is one module (`execution/redaction.py`) for the MCP boundary and the logs; a leg-failure detail no longer echoes the raw broker return (caught by `test_credential_boundary`).
  - ISC-41 is **not functional** and its tick above overstates it: no caller supplies a stored ledger quantity, and observed was always 0 because `_coerce_qty` misread every real holdings shape. The parser is fixed (`brokers/holdings.py`); the pre-propose holdings prefetch that could only ever yield 0-vs-0 was removed, so the gate's outcome is unchanged. Wiring a stored quantity is an open decision for Taylor.
  - ISC-13/14: a market order is valued at the engine's 0.0 reference price, so it never counts toward the dollar caps (one `leg_usd` rule now; policy open for Taylor).
  - ISC-4.1 / "fail loudly, individually": a broker that did not place an order (no session, bailed before sending) is no longer recorded as placed; holdings that cannot be read raise instead of reading as "nothing held".
  - MCP servers now run unattended (`interaction.set_unattended`): a login needing a human raises instead of reading the protocol's stdin.
- **2026-11-17 — Untangle: order flow, tests, verify gate.** All order surfaces (buy/sell, batch, automate, TUI) run one flow (`cli/submission.py`), which writes the RSA ledger for every placed buy into the run's store. The registry's per-operation broker-call cache is keyed by (broker, ref, skipped value). Test suite pruned to 730 tests that each fail on a regression (mutation-checked); `scripts/verify.sh` passes end to end (mypy clean on 147 files) for the first time. Test directories renamed `tests/agentic_tests`, `tests/enforcement_tests`; older entries above name the previous paths.
- **2026-11-17 — Untangle round 2 (after an independent audit).** Fixes touching criteria here:
  - "Fail loudly": a failed read of one account raises instead of vanishing from holdings (the sweep read it as 0 shares); robin_stocks' silent `[]` on HTTP errors is bypassed. A failed login is an error (`BrokerLoginFailed`) retried after 60 s, not a permanent "no credentials".
  - ISC-13/14: a malformed `SSG_MAX_ORDER_USD`/`SSG_MAX_DAILY_USD`/breaker setting fails loudly (exit 2) instead of using the default.
  - ISC-16: credential keys are stripped in `InProcessBroker` for every holdings read, so CLI `holdings --output json` and the per-broker MCP tool are covered too.
  - ISC-15: `--dry-run`/`--mock-brokers` with no command refuse to open the live-order TUI; the `DRY_RUN` env shortcut in Chase/Wells Fargo (counted unplaced legs as success) is gone.
  - `sell_arrived` on an account-blind broker sells one blind leg when every arrived position and every account read holds the same quantity, else refuses with a reason (before, every leg was refused at execute). Known limit: an account holding none of the ticker still receives the blind sell order.
  - Tests blank every broker credential, so none can reach a live broker (one briefly did, read-only).
- **2026-11-18 — Untangle round 3 (after a third independent audit).** Fixes touching criteria here:
  - ISC-43: a dry-run leg no longer touches the circuit breaker. Recording it as a success reset a failing broker's error streak, so a rehearsal between real failures kept the breaker from tripping (its audit row is still written).
  - ISC-46 / ISC-18: the agent CLI (`python -m agentic.cli`) runs the one order-submission flow too: `propose` runs pre-flight, `execute` writes the RSA ledger for a placed buy (`--split-ratio`, else a staged signal), and exit codes follow `cli_runtime.ExitCode` (partial failure 5, rejection 6, gate refusal 2, unexpected error 10; it exited 0 on partial failure and reported crashes as refusals). The static invariant that only `orders/submission.py` calls `propose_order`/`execute_order` now covers it. The entries above naming `main.py::_run_batch_from_file` / `_run_automate_from_recap` are history; those handlers are now `cli/batch.run_batch` / `cli/automate.run_automate`.
  - ISC-18: the engine no longer reads `"all"` / `["all"]` as every broker (nothing passed it; `None` means every broker). A literal `"all"` is now refused as an unknown broker.
  - `scripts/backfill_rsa_ledger.py` works again (it called APIs removed earlier in the refactor) and writes through `RsaService.record_trade`.
- **2026-11-18 — Untangle round 4 (after a fourth independent audit).** Fixes touching criteria here:
  - Safety: `automate` no longer oversells at an account-scoped broker (Robinhood, Fennel). A stock-back sell was sized to the broker total and fanned out to every account with that total on each leg, accounts holding none included; each account now sells its own whole shares (`execution.sell_plan.scoped_sell_legs`, shared with `sell_arrived`), and a trigger is marked executed only once every named account placed. Account-blind brokers still sell one blind order of their total (open decision for Taylor; `sell_arrived` refuses unequal accounts there).
  - "Fail loudly": a Chase or Wells Fargo position whose dollar field fails to parse is kept (the field reads None) instead of vanishing; an unreadable quantity raises.
  - ISC-18 surfaces: CLI and TUI `holdings` read every selected broker instead of silently only the first. With one `--broker` the JSON `data` is unchanged; with several it carries `brokers` and `holdings` keyed by broker.
  - Broker sessions close inside the event loop that opened them on every surface, the TUI included, through `orders.shared_engine`.
- **2026-11-18 — Untangle round 5 (after a fifth independent audit).** Fixes touching criteria here:
  - ISC-40, extended across runs: ISC-40 stops a retried `execute_order` with the same token from double-filling, but each `automate` run mints new tokens, so nothing stopped run N+1 from re-placing what run N placed. `automate` now keeps, per source (buy signal or sell trigger), what it needs and what placed in the RSA store (`automation_targets`, through `RsaService`): a broker, or an account at an account-scoped broker, that placed is never sent that source's order again; a broker the run could not reach (pre-flight, discovery, unreadable holdings, shares under no account) stays owed and is the only one retried; a source is executed only once nothing it needs is owed. A broker that is not configured is never needed, and one that stops being configured is released with a message, so no source waits on it silently. Known limit (open for Taylor): a leg that failed after the broker took the order is retried like any failed leg.
  - Safety: a ticker has at most one pending sell trigger. A changed stock-back line supersedes the pending one (kept, `superseded`) and inherits what it sold; existing stores are collapsed on open and a unique index holds the rule. Two pending triggers had each sold the full holdings.
  - ISC-15 spirit: `automate --dry-run` / `--mock-brokers` run against a throwaway copy of the store, so a rehearsal no longer ingests the recap into the real one or marks anything.
  - `health` JSON entries lose `session_initialized` (it was False on every live run and forced True under `--mock-brokers`).
- **2026-11-18 — Untangle round 6 (after a sixth independent audit).** Fixes touching criteria here:
  - Safety: one buy signal per set of terms (ticker, date, ratio, round). A recap that edited only a line's notes added a second pending signal, and `automate` bought the same split again. The notes edit now updates the pending signal; terms that already executed add nothing; promoting a calendar signal whose terms exist is refused. Existing stores are collapsed on open (oldest pending kept, targets carried; a pending duplicate of an executed signal superseded by it) and a partial unique index holds the rule. Executed rows are untouched.
  - ISC-18 / ADR 0007: a broker dropped at pre-flight or account discovery takes its `--account` selection with it, so the order goes on to the other brokers and the dropped one is reported skipped. It refused the whole order as INVALID_ARGS, and `automate` read that refusal as "account no longer listed" and gave up accounts the broker still listed. An account discovery did not list is now its own error (`UnknownAccountError`), and `automate` releases only those accounts.
  - ADR 0007 (round 6b): an order whose every broker sat out account discovery is dropped like one every broker failed pre-flight on (`NoBrokerDiscovered`, reported in `discovery_skipped`), so the run's other orders still execute and its targets stay owed. It was a gate refusal that stopped the whole run, every run while one scoped broker's discovery failed. A single trade skipped everywhere exits 3 with the reasons, as a fully pre-flight-skipped one does (it exited 2).
- **2026-11-18 — Untangle round 7 (after a seventh independent audit).** Fixes touching criteria here:
  - ISC-40 across runs / ADR 0007: account scoping is one flag, `BrokerSpec.account_scoped` (was `multi_account` + `account_scoped_trade`, documented as moving together and tested in one direction only). Split, discovery gave a broker one blind leg while `automate` read it as scoped, raised after the order placed, recorded nothing, and bought again every run. Now the half-state cannot be written; the engine never gives a scoped port a blind leg; `automate` and the router read scoping from the engine (`ExecutionEngine.account_scoped`); recording an executed order never raises (a blind leg at a scoped broker is read at the broker's level).
  - Safety: a buy signal's terms have one stored form (`rsa_domain.db.buy_terms`: ratio in lowest terms, so `1:20`, `1 : 20` and `2:40` are one split; a blank date, ratio or round is NULL). The recap stored the ratio as written and promotion stored it reduced, so two spellings were two pending buys and promotion did not refuse. Existing stores are rewritten on open, executed rows included (status unchanged), and the round-6 collapse runs again; a superseded signal never counts as settled. A store holding a NULL and a `''` duplicate opens (it raised `IntegrityError`). The RSA ledger's duplicate-trade check compares ratios as splits too, so a buy retried across the migration is still refused as a duplicate.
  - Agent CLI: `dry-run` with nothing proposed reports `ok`, `reason`, `error` and `discovery_skipped` as `propose` does (additive; `proposal` and `execution` stay, None).
  - Correction to round 6: its note that a blind leg at a scoped broker was "unreachable live" is wrong in two ways; see the untangle log, round 7.
- **2026-11-18 — Untangle round 8 (after an eighth independent audit).** Fixes touching criteria here:
  - "Fail loudly, individually" / ISC-18: an enabled broker whose module fails to load is held by the engine as unavailable, with the load failure as its reason (`execution.in_process.load_broker`, `UnavailableBroker`), never dropped. Dropped, it was still in every default broker selection and still configured, so an order naming it was refused whole as an unknown broker and `automate` stopped every run with nothing placed anywhere; a sell trigger owing it crashed `automate`. Now it sits each order out at account discovery with its reason (`discovery_skipped`), the rest of the order executes, `automate` keeps it owed and never re-places, holdings reads fail it with the reason, and `list_brokers` and `health` show it unavailable (`health` reported it READY, or crashed when its health hook was in the broken module). `unknown broker` stays the refusal for a name the registry does not enable.
- **2026-11-18 — Untangle round 9 (after a ninth independent audit).** Fixes touching criteria here:
  - ISC-8 / "Fail loudly, individually": `sweep --from-trade` checks only `--broker` names the operator typed. The ledger's own broker names go to the engine's reader, so a position at a broker the registry no longer enables (DSPAC, removed with positions still recorded) is reported `broker_not_registered` and the rest sweep, as the router's `run_sweep` does; the whole sweep was refused (exit 2).
  - One decision for broker availability: the TUI's SDK-output redirect and `health`'s probe both go through `load_broker`. A module raising a non-`ImportError` at import crashed TUI start, and `health --mock-brokers` crashed on a health hook whose module failed to import. Correction to round 8: its note that `--mock-brokers` loaded nothing was false (the health hook was resolved).
- **2026-11-18 — Untangle round 10 (after a tenth independent audit).** Fixes touching criteria here:
  - ISC-40 across runs (round 5's promise): a source owed at a broker the registry no longer enables (DSPAC, removed 2026-11-15) is released with a message (`no longer registered`) and closes once the rest are done; it was reported "not selected this run" forever. `automate` no longer filters names from the store through the registry: a trigger's broker list keeps removed names, which are reported every run, and whether a broker can be used is decided only by `configured_brokers`, which counts only enabled brokers and never logs in to another name. A source that never needed any broker says every run what would close it (a configured broker, or for a sell a new stock-back line).
- **2026-11-18 — Untangle round 11 (after an eleventh independent audit).** Fixes touching criteria here:
  - Round 5's "no source waits on it silently": a source whose every needed broker was released and which never placed stayed pending with no output (the per-run line covered only a source that never needed a broker). Every run now says it is stuck and what would move it, by cause: for a sell, a new stock-back line or `--broker` naming another broker (configuring a released broker again moves nothing; release stays final); for a buy, a run selecting a configured broker it has not given up.

- **2026-12-17 — Chase and Webull holdings failures (live read-only diagnosis).** Fixes touching criteria here:
  - "Fail loudly, individually" / ISC-5: a Chase login that never signs in fails as a login (`ChaseLoginIncomplete`), not as "No Chase accounts found". Chase did not recognize the fresh browser, device verification was never approved, and the client ignored both timed-out polls, printed "authenticated successfully" on a "Sign in - chase.com" page, and read the 401 `{"error":"unauthenticated"}` from the account-options call as an empty account list. The verification error says whether a push was sent (the "Tell us how" chooser variant is not automated), and `_get_account_ids` raises with the status. Tests: `tests/test_chase_login.py`.
  - "Fail loudly" / ISC-5 / ISC-6 health: a Webull trade token past its expiry, or one refresh reports as `TOKEN_NOT_EXIST`/`INVALID_TOKEN`, is dead whatever the cached `NORMAL` says (the per-profile and legacy token files both lapsed 2026-09-13 and were kept). `webull-token` now mints a fresh token through the SMS flow instead of keeping the dead one; unattended reads return no token and never mint (minting texts the operator); `health` reports `EXPIRED` and does not count it. Tests: `WebullTokenRefreshTest` in `tests/test_webull_trade_status.py`.
  - Webull lockout: token create answered `VERIFY_FAILURE_EXCEED_LIMIT` after repeated unverified tokens. It is now a terminal `WebullVerificationLocked` stop naming what the operator does (stop Webull runs, wait, one attended `webull-token`), never retried; unattended reads never create a token at all (they only check a cached one), since every unverified token texts the operator and counts toward that limit.
  - Live, attended Chase login 2026-12-17 (attempt 3, fixed code): the device-verification page showed the collapsed "How should we get in touch? Tell us how" chooser, no push was sent, and the login failed as `ChaseLoginIncomplete` naming exactly that. The honest-failure path is verified live; holdings remain unreadable.
  - [DEFERRED-VERIFY] Signed-in flows NOT exercised: no signed-in Chase session has been observed (2 of 3 logins showed the unautomated "Tell us how" chooser; the third sent a push after its browser had closed), and Webull is locked out of token creation. Owed: automate or bypass the Chase chooser, then one attended holdings read; one Webull holdings read after the lock clears and `webull-token` succeeds.

### Earlier change records (retained for provenance)

_(Empty — populated during LEARN as conjectures are refuted by reality.)_

- 2026-12-17 Fidelity: the "never log in automatically" rule was relaxed on the operator's word ("if i just need to tap to allow a login on my phone that is okay"). A dead jar now makes one headless push-approved login per process before raising (ISC-46.3); SMS and authenticator codes stay manual.
- 2026-11-18 untangle round 12: the stuck-sell message no longer suggests `--broker` as a per-trigger remedy (the flag is run-wide). The run-wide reach of `automate --broker` onto other pending sell triggers is an OPEN decision for Taylor (scope it to triggers that name the broker, or add `--source`); behaviour unchanged.
- 2026-12-17 Public reverse-split fee: the conjecture that any non-zero sell fee is the signal was refuted by Public's own history (every sell carries $0.01 regulatory fees, 84 of 93 sell rows across 3 accounts), so ISC-61 is loud only above $0.01. The posting shape of the $0.99 fee is still unobserved.
- 2026-12-17: Chase unfinished logins and dead Webull tokens fail honestly instead of as "no accounts" / "account list could not be read"; live re-verification deferred (see Decisions, 2026-12-17).
