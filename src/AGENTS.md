# CORE APPLICATION LAYER KNOWLEDGE BASE

**Location:** `src/`
**Focus:** CLI/TUI dispatch, order submission, execution runtime, RSA domain

## OVERVIEW
Application control plane. Routes actions, enforces runtime contracts, and coordinates broker + TUI layers.
Root AGENTS.md conventions apply; this file only covers src-layer routing/runtime specifics.

## STRUCTURE
```
src/
├── main.py            # Dispatcher: argparse + the COMMANDS table + run_cli; handlers live in cli/
├── cli/               # Command handlers (trade, batch, automate, sweep, signals, status, holdings, health, credentials) + shared common
├── orders/            # submission.py (submit_orders: the one order flow), shared_engine.py (get_engine), rsa_reader.py
├── cli_runtime.py     # ExitCode, CliRuntimeError, ExecutionContext, JSON response envelopes
├── settings.py        # Where state lives on disk (.env, tokens/, logs/, the SQLite store), anchored to the project root
├── interaction.py     # How broker code asks the operator (ask, set_unattended, InteractionRequired)
├── setup.py           # Interactive credential wizard writing .env entries
├── rsa_domain/        # The RSA domain: service.py (RsaService), ledger, recap, sweep, ratio, dates, db, model, signals/
├── execution/         # ExecutionEngine (engine.py) — the execution core; adapters sit on top (ADR 0006)
├── agentic/           # FastMCP tool registration (router/_server.py, router/rsa_tools.py) + subprocess broker transport; thin adapter over execution/
├── enforcement/       # Order enforcement gate: limits, freeze, circuit breaker, audit
├── brokers/           # Broker adapter layer (see src/brokers/AGENTS.md)
└── tui/               # urwid terminal interface (see src/tui/AGENTS.md)
```

## WHERE TO LOOK
| Task | Location | Notes |
|------|----------|-------|
| Add/change CLI action | `main.py` (`COMMANDS` table) + `cli/` handler | One `Command` entry names the handler, its args, and whether it honors `--account`, accepts `--from-file`, or needs a human |
| Order submission (every surface) | `orders/submission.py` (`submit_orders`) | sessions → pre-flight → propose every order → execute → RSA ledger for placed buys; returns a `Submission` |
| Buy/sell flow | `cli/trade.py` (`run_trade`) | Builds one `Order`, runs `cli/common.submit`, renders the envelope |
| Batch order file flow | `cli/batch.py` (`_validate_batch_orders`, `_run_batch_from_file`) | Validates schema and broker selection before execution |
| Automation from recap | `cli/automate.py` (`_run_automate_from_recap`) + `rsa_domain/recap.py` | Recap parsing + due-signal execution path |
| Sweep / signals / status | `cli/sweep.py`, `cli/signals.py`, `cli/status.py` over `rsa_domain/service.py` (`RsaService`) | The CLI and the router's RSA tools share that service |
| Runtime envelope/errors | `cli_runtime.py` | Source of truth for machine-readable CLI responses |
| Order execution + gating | `execution/engine.py` (`ExecutionEngine`), via `orders/shared_engine.py`'s `get_engine()` | `validate_targets` → `propose_order` → `execute_order`; enforcement gate runs inside propose/execute |
| Router RSA/signal MCP tools | `agentic/router/rsa_tools.py` (`RsaTools`) | The engine has no RSA methods |
| On-disk paths | `settings.py` | `.env`, `tokens/`, `logs/`, `store_path()`; never cwd-relative |
| Operator prompts (MFA, PIN) | `interaction.py` | `await interaction.ask(...)`; unattended runs raise `InteractionRequired` (exit 7) |
| Setup credentials | `setup.py` | Writes `.env`; not packaging/build setup |

## CONVENTIONS (SRC-SPECIFIC)
- Keep `main.py` as dispatcher; put command handlers in `cli/` and broker-specific behavior in broker modules.
- Route all CLI JSON output through `build_response_envelope` helpers.
- Respect `ExecutionContext`: request IDs, non-interactive mode, output mode, and log file path.
- When non-interactive mode is set, `interaction.set_unattended(True)` makes any operator prompt raise `InteractionRequired`, which `main` maps to exit code 7; commands marked `interactive_only` are refused up front.
- Place orders only through `orders/submission.submit_orders` (CLI handlers via `cli/common.submit`, which maps a propose-time `OrderRefused` to exit 2 and an execute-time rejection to exit 6). Under `src/main.py`, `src/cli/`, `src/tui/` and `src/orders/`, only that module calls `engine.propose_order`/`execute_order`; `tests/test_order_submission.py` holds it so. The router and the agent CLI under `agentic/` drive the engine's propose/execute themselves, by design. Handlers take an optional `Brokerage` (engine + session initializer); tests pass `tests/engine_fake.FakeEngine` instead of patching module globals. Do not call broker SDKs directly from handlers. See `docs/adr/0006-execution-engine-as-core.md`.
- Keep broker function lookup centralized through `brokers/registry.py` (the single source of truth; ADR 0004). Resolve at the call site via `registry.resolve_trade/holdings/validate`; never snapshot a broker-function map at import. Check user-named brokers with `cli/common.check_brokers`.
- Resolve on-disk paths through `settings.py`; the RSA store is `settings.store_path()` (`SSG_DB_PATH`, else `logs/automation.sqlite3` under the project root).
- RSA logic goes through `RsaService` (`rsa_domain/service.py`); CLI handlers and MCP tools only adapt its inputs and outputs.

## ANTI-PATTERNS (SRC LAYER)
- Adding new action logic directly in argument parsing blocks without a `Command` entry in `COMMANDS` and the runtime envelope flow.
- Returning ad-hoc JSON/print payloads instead of standardized envelope + exit code handling.
- Bypassing `_validate_batch_orders` before running batch trades.
- Duplicating broker readiness checks outside `BrokerSpec.missing_credentials()` and the `health` command.
- Reimplementing a sweep, scan, recap or ledger step in a handler or tool instead of calling `RsaService`.
- Turning `setup.py` into setuptools logic (it is a credential wizard module).

## COMMANDS
```bash
uv run --python 3.14 python src/main.py --help
./stockshotgun health --output json
./stockshotgun automate --recap-file recap.txt --dry-run --output json
bash scripts/verify.sh
```

## NOTES
- `main.py` holds the parser and dispatch; the per-command policies are the fields of each `Command` in `COMMANDS`.
- Root `stockshotgun` shim and `pyproject.toml` console script both target `main:main`.
