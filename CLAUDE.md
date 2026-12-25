# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

StockShotGun is a multi-broker trading application that allows submitting orders to multiple brokerage accounts simultaneously. It's designed for reverse split arbitrage trading where speed and coordination across multiple brokers is essential.

The application supports both CLI and TUI (Terminal User Interface) modes for flexibility in different use cases.

## Architecture

### Core Components

**src/brokers/** - Modular broker integrations
- Each broker has its own module (13 brokers supported: Robinhood, Tradier, TastyTrade, Public, Firstrade, Fennel, Schwab, BBAE, SoFi, Webull, Wells Fargo, Chase, Fidelity)
- All broker modules follow one contract (full detail in `src/brokers/AGENTS.md`). Every function takes the broker's session payload as its first argument:
  - `{broker}Trade(session, side, qty, ticker, price)` (plus `account_id` when account-scoped) - `True` placed, `False` definitely not placed, raises when the outcome is unknown. That is the contract new code must meet; most existing brokers do not fully meet it yet (see "Trade outcomes today" below)
  - `{broker}GetHoldings(session, ticker=None)` - `{account_id: [position, ...]}`, `{}` when nothing is held, raises when any account cannot be read
  - `get_{broker}_session()` - takes no arguments and returns the session payload (`None` when not configured, raises when the login failed)
- Most brokers use API-based authentication; Wells Fargo and Chase use browser automation on every call (see Browser Automation Pattern section). SoFi and Fidelity are HTTP-first, using a browser only to mint a session and never per order: SoFi launches a headless browser once per process to log in and harvest cookies, Fidelity uses a saved login plus an occasional headless token re-harvest, and a headless push-approved re-login (at most once per process) when the saved login dies
- `registry.py` - Single source of truth for everything per-broker (ADR 0004): one `BrokerSpec` carries identity, `credentials` (each a `Credential(env, label, required)`, also the setup prompt), `credential_alternatives`, `rate_limit`, the lazy `"module:symbol"` function bindings, the `authenticate`/`health`/`setup` hooks and the capability flags. Callers reach a broker's trade/holdings/validate only through `registry.resolve_trade/holdings/validate`, whose wrapper looks up the session, skips an unconfigured broker, spends one rate-limit slot and then calls the function
- `browser_utils.py` - Shared zendriver plumbing (`create_browser`, `stop_browser`, page-readiness polling) and the `BrowserBrokerClient` base class (lazy browser, trade lock, order timeout) that Wells Fargo and Chase subclass; SoFi uses it for its once-per-process login and cookie harvest, and Fidelity for login and token re-harvest only
- `base.py` - Shared infrastructure:
  - `http_client` - Shared async HTTP client with connection pooling and HTTP/2 support
  - `rate_limiter` - Per-broker rate limiter, paced by each spec's `rate_limit`
  - `api_cache` - In-memory LRU cache for API responses (5 minute TTL)
  - `retry_operation` - Exponential-backoff retry for transient failures only (network errors, timeouts, HTTP 5xx and 429); `HttpStatusError` carries a status so it is visible to it
  - `normalize_qty` / `format_qty` and `broker_event`
- `session_manager.py` - Owns the session lifecycle: one login per broker per process, via the broker's `get_{broker}_session()`. A broker without credentials has a `None` session and is skipped; a failed login raises `BrokerLoginFailed` (remembered for 60 seconds so queued legs do not each log in again); selective broker initialization reduces startup time
- `holdings.py` - The one reader of the holdings shape (`positions`, `quantity_by_account`, `total_quantity`)
- `accounts.py` - The blind-account placeholder `BLIND_ACCOUNT_ID` (`"primary"`) and `is_blind`
- `errors.py` - `BrokerLoginFailed`

**src/tui/** - Terminal User Interface components
- `app.py` - Main TUI application entry point with `run_tui()` function
- `config.py` - TUI palette and modal dimensions
- `holdings_view.py` - Display broker holdings in the TUI
- `response_handler.py` - `ResponseWriter` redirects stdout/stderr into the response box (debounced, with a log-verbosity filter)
- `input_handler.py` - The modal input dialog; `run_tui` installs it with `interaction.set_prompt_handler`, so a broker's `interaction.ask(...)` shows a modal
- `broker_auth.py` - The "Auth Browsers" button: runs each broker's `BrokerSpec.authenticate` hook
- `broker_status.py` - Each broker's status-line state (queued/placed/failed/skipped), computed from the order outcomes
- Orders go through the shared submission flow (`src/orders/submission.py`); `main.py` imports the TUI only when it launches it

**src/main.py** - Application entry point (launched from the repo root via the `./stockshotgun` shim, which puts `src/` on `sys.path`)
- If arguments provided → CLI mode
- If no arguments → TUI mode
- `COMMANDS` is the command table: each `Command` names its handler, its own arguments, and the policies dispatch applies (`honors_account`, `accepts_from_file`, `interactive_only`)
- Handles broker selection via `--broker` flag or defaults to all enabled brokers
- Dispatches to `src/cli/` handlers, which execute orders through `ExecutionEngine` (see below)

**src/execution/engine.py** - `ExecutionEngine`, the execution core (ADR 0006)
- Every surface — CLI (`trade`/`batch`/`automate`), TUI, and the agentic/MCP router — is a thin adapter over this one engine
- Core API: `propose_order(...)` → `execute_order(proposal_id, ...)` (two-phase propose/execute), plus `validate_targets(...)` for pre-flight broker validation (the engine holds each broker's validate fn itself) and `read_holdings(...)`
- The engine executes orders and knows nothing of the RSA ledger, the signal calendars or EDGAR; the RSA and signal MCP tools live in `src/agentic/router/rsa_tools.py` over `src/rsa_domain/service.py`
- CLI, TUI and the agent CLI (`agentic/cli.py`) never call propose/execute directly: `src/orders/submission.py` (`submit_orders`) is the one order-submission flow — sessions, pre-flight, propose every order, execute, RSA ledger write for each placed buy — returning a typed `Submission` each surface only renders. `cli/common.submit` adapts it for the CLI; the process's one engine is `orders/shared_engine.get_engine()`; handlers take an optional `Brokerage` (engine + session initializer) so tests inject `tests/engine_fake.FakeEngine`. The agent CLI runs it in its two steps: `propose_orders` for `propose`, `execute_stored_proposal` for `execute` (which may run in another process and still writes the ledger for a placed buy), `submit_orders` for `dry-run`; its exit codes follow `cli_runtime.ExitCode`
- Full history and rationale: `docs/adr/0006-execution-engine-as-core.md` (Accepted)

**src/orders/** - The order-submission flow and its engine singleton
- `submission.py` - `submit_orders` (= `propose_orders` + `execute_proposed`), `execute_stored_proposal`, `Order`, `Submission`, `OrderRefused`, the typed-result renderers (`render_execution_result`, `Submission.results`, the one way an order run is counted) and the RSA ledger write for placed buys
- `shared_engine.py` - `get_engine()`, built on first use, and the live session hooks `init_live_sessions` / `shutdown_sessions`
- `rsa_reader.py` - `ledger_reader`, the RSA domain's holdings reader over an engine

**src/rsa_domain/** - The reverse-split-arbitrage domain, over one SQLite file
- `service.py` - `RsaService`: the one entry point for sweeps (ledger trades and ad hoc tickers), signal scans, recap ingestion, trade recording, status and split terms. The CLI (`sweep`, `signals`, `status`, `automate`) and the router's RSA tools are adapters over it
- `ledger.py` (`RsaStore`: trades, positions, sweep state), `recap.py` (chat-recap parser and the signal store, `AutomationRecapStore`), `sweep.py` (classification and `BROKER_PROFILES`), `model.py`, `ratio.py` (`parse_ratio`), `dates.py`, `db.py` (the schemas and connections), and `signals/` (Nasdaq, FINRA and EDGAR source adapters)

**src/settings.py** - Where state lives on disk, resolved once and anchored to the project root: `.env`, `tokens/`, `logs/`, the SQLite store (`store_path()`), the state and MCP log directories. Importing it loads `.env`

**src/interaction.py** - How broker code asks the operator for something (`await interaction.ask(prompt)`). The surface sets the mode once per process: console by default, the TUI modal, or unattended (`--non-interactive`, the MCP servers), where a question raises `InteractionRequired`, which the CLI maps to exit code 7

**src/setup.py** - Interactive credential setup wizard
- Prompts per credential from each broker's `BrokerSpec.credentials`, or runs the spec's own `setup` flow (TastyTrade)
- Skips brokers whose required credentials already exist when asked, and keeps every `.env` line it does not own
- Stores credentials in `.env` file (never commit this file)

### Key Design Patterns

1. **Async-First Architecture**: All broker operations use `asyncio` for concurrent execution. `ExecutionEngine.execute_order` fans out per-account (not just per-broker — a broker with taxable + IRA accounts submits both legs concurrently), so trades are submitted simultaneously rather than sequentially.

2. **Engine-as-Core, Adapters at the Edge (ADR 0006)**: CLI, TUI, and the agentic/MCP router are all thin clients of the same `ExecutionEngine` (`src/execution/engine.py`) — one propose path, one execute path, one result type. This provides:
   - Real per-account fan-out for every caller, not just agents
   - `--dry-run` as a full-pipeline rehearsal: `propose_order(dry_run=True)` + `execute_order(dry_run=True)` exercises limits, freeze list, reconciliation, and token minting with no orders placed — not a credentials-only readiness check
   - One submission flow and one result type for every surface (`src/orders/submission.py`), rendered to the legacy counts via `render_execution_result` / `Submission.results`
   - Enforcement gates (limits, freeze, circuit breaker, audit) run once, in `src/enforcement/`, for every surface
   - See `docs/adr/0006-execution-engine-as-core.md` for the full before/after and migration history

3. **Centralized Configuration**: `src/brokers/registry.py` is the single source of truth for everything per-broker (ADR 0004). The session manager, the engine, setup, the CLI/TUI (which resolve a broker's functions where they call them, never at import), and the agentic router all derive from it. On-disk paths resolve in `src/settings.py`. When adding a new broker, see "Adding a New Broker" below: one `BrokerSpec` and the broker module, nothing else registers it (the RSA domain keeps its own per-broker settlement table, `BROKER_PROFILES`, and a test holds it to the registry).

4. **Session Management**: The `BrokerSessionManager` owns the session lifecycle. A broker's `get_{broker}_session()` is a plain login that returns the payload; the manager runs it once per process (under a per-broker lock) and caches the result, including "not configured" (`None`).

5. **Error Handling**: Individual broker (or per-account leg) failures don't halt the entire operation. `ExecutionEngine.execute_order` reports per-leg `ok`/`reason` results independently; `render_execution_result` renders those into `successful`/`failed`/`skipped` counts per leg, so some legs can complete while others fail without aborting the batch. A trade function's return is read one way: only `True` or a `ConfirmedFills` (`src/brokers/accounts.py`, TastyTrade's fill evidence) is a placed order, so `False` and `None` are recorded as `broker_reported_failure` and an exception as `broker_sdk_failure`; a broker that cannot know whether an order went through (a timeout after submit) must raise rather than return `False`.

   **Trade outcomes today:** that is the contract new broker code must meet, not what every broker does. Robinhood, Tradier, Public, Firstrade, Schwab, Webull, BBAE, Fennel and SoFi each catch an exception raised while placing and report that account as not placed (`False`, or counted out of `success_count > 0`), so a `False` from them can still be an order that went through. Chase and Wells Fargo wrap `BrowserBrokerClient.trade`, whose `_trade_impl` paths still return `False` for some post-submit outcomes (the untangle log, `docs/refactor/untangle-log.md`, lists Chase's order left open and Wells Fargo's missing confirmation). TastyTrade lets a placement exception propagate, and Fidelity raises `FidelityOrderAmbiguous` for an unknown outcome.

6. **Account scoping**: `account_scoped=True` (Robinhood, TastyTrade and Fennel) means the engine sends one leg per real account id and the trade function places exactly one order for its `account_id`. Every other broker is account-blind: it gets one "blind" leg (`accounts.BLIND_ACCOUNT_ID`) and fans out across its own accounts. The production engine leaves blind brokers out of live proposals (README, Live admission and recovery). The engine never sends a scoped broker a blind leg, and a leg addressed to a real account on an account-blind broker fails with `account_scoped_dispatch_unsupported` (ADR 0007). It is one flag: the trade fn's `account_id` keyword, the session's real `account_ids` and the per-account legs are one fact. Callers that reason about legs ask `ExecutionEngine.account_scoped`.

### Concurrency & Async Patterns

The application implements several patterns to ensure true concurrent execution and responsive UI:

1. **Blocking SDK Calls**: Many broker SDKs are synchronous. All blocking calls are wrapped with `asyncio.to_thread()` to prevent blocking the event loop:
   ```python
   # Bad: Blocks the event loop
   async def myBrokerTrade(side, qty, ticker, price):
       result = broker_sdk.place_order(ticker, qty)  # BLOCKING

   # Good: Runs in thread pool
   async def myBrokerTrade(side, qty, ticker, price):
       result = await asyncio.to_thread(broker_sdk.place_order, ticker, qty)
   ```

2. **Rate Limiting**: Broker functions do not call the rate limiter. The registry wrapper spends one slot per call, paced by the spec's `rate_limit` (requests per second). The one exception is a spec with `paces_own_requests=True` (Webull), whose module spends a slot per signed request because one call can send several.

3. **Shared HTTP Client**: Use the shared async client from `src/brokers/base.py` for connection pooling and HTTP/2 support:
   ```python
   from .base import http_client

   async def myBrokerGetHoldings(session, ticker=None):
       response = await http_client.get(url, headers=headers)
       # Automatically uses connection pooling (20 keepalive, 100 max connections)
   ```

4. **Session Caching**: Do static lookups (profiles, account lists) once, in the session getter, and return them in the payload. The manager caches the payload; there is no init-once bookkeeping to write:
   ```python
   async def get_mybroker_session():
       token = os.getenv("MYBROKER_TOKEN")
       accounts = await fetch_account_list(token)
       return {"token": token, "account_ids": accounts}
   ```

5. **API Response Caching**: Use `api_cache` from `src/brokers/base.py` for frequently-accessed static data:
   ```python
   from .base import api_cache

   # Check cache first
   cached_data = api_cache.get(f"mybroker_profile_{user_id}")
   if cached_data:
       return cached_data

   # Fetch and cache
   data = await fetch_profile()
   api_cache.set(f"mybroker_profile_{user_id}", data)  # TTL: 5 minutes
   ```

## Development Commands

### Setup and Installation
```bash
# Install dependencies (uv owns the lockfile; there is no requirements.txt)
uv sync

# Configure credentials
./stockshotgun setup
```

Package layout is src-based (`[tool.setuptools.package-dir] "" = "src"`), so
`brokers`, `cli`, `execution`, `enforcement`, `agentic`, `tui`, `orders`, and
`rsa_domain` (plus `settings`, `interaction` and `cli_runtime`) are top-level
importable modules rooted at `src/`. The `./stockshotgun` shim prepends
`src/` to `sys.path`; invoking modules directly needs `PYTHONPATH=src`.

### Running the Application
```bash
# TUI mode (interactive)
./stockshotgun

# CLI mode - buy/sell orders
./stockshotgun --mock-brokers --dry-run buy 10 TSLA  # Rehearsal; a live order without a limit price is refused
./stockshotgun sell 5 AAPL 175.50       # Limit order; live legs go only to account-scoped brokers
./stockshotgun buy 10 TSLA 250 --broker TastyTrade  # Specific broker

# View holdings
./stockshotgun holdings TSLA --broker Fennel

# Scan the Nasdaq splits calendar for reverse-split signals, then list what's staged
./stockshotgun signals scan
./stockshotgun signals list --status new

# Aggregate JSON snapshot of RSA state (trades + positions + signal counts) for Pulse polling
./stockshotgun status

# Equivalent without the shim
python3 src/main.py --mock-brokers --dry-run buy 10 TSLA
```

### Agentic / MCP surfaces
```bash
# JSON agent CLI (propose → execute), MCP router, single-broker MCP server
PYTHONPATH=src uv run python -m agentic.cli --json list-brokers
PYTHONPATH=src uv run python -m agentic.router
PYTHONPATH=src uv run python -m agentic.broker Fennel
```

### Type Checking and Linting
```bash
# Full gate: mypy + py_compile + plugin manifest validation + --help smoke tests
scripts/verify.sh

# Individually
uv run --python 3.14 mypy . --show-error-codes --pretty --ignore-missing-imports
uv run --python 3.14 python -m py_compile stockshotgun src/main.py src/setup.py \
    src/brokers/*.py src/tui/*.py
```

### Tests
```bash
# Use the project venv — system python3 lacks h2 and other deps
.venv/bin/python -m pytest -q
```

pytest is configured in `pyproject.toml` (`pythonpath = ["src"]`, `testpaths = ["tests"]`). Tests sit in `tests/`, with the agentic tests in `tests/agentic_tests/` and the enforcement tests in `tests/enforcement_tests/`. `tests/conftest.py` gives every test its own `SSG_DB_PATH`, blanks every broker credential and blocks the live Nasdaq and FINRA fetches, so no test can reach a live broker or the real store. Order-submission tests inject `tests/engine_fake.FakeEngine`.

## Adding a New Broker

### Standard Pattern (API-based brokers)

The contract each function follows (arguments, return values, what raises) is in `src/brokers/AGENTS.md`; `src/brokers/tradier.py` is a short real example of an API broker.

1. **Create broker module** in `src/brokers/{broker}.py` with:
   - `{broker}Trade(session, side, qty, ticker, price)` - async; returns `True` only for a placed order, `False` for a definite refusal, and raises when the outcome is unknown
   - `{broker}GetHoldings(session, ticker=None)` - async; `{account_id: [position, ...]}`, `{}` when nothing is held, raises when any account cannot be read
   - `{broker}Validate(session, side, qty, ticker, price)` - optional; `(True, "")` or `(False, reason)`
   - `get_{broker}_session()` - async, takes no arguments, returns the session payload (account ids, tokens); the session manager runs it once per process
   - **IMPORTANT**: Wrap all blocking SDK calls with `await asyncio.to_thread()` (see Concurrency Patterns above)
   - Do NOT call the rate limiter or look up the session yourself; the registry wrapper does both
   - Use shared `http_client` from `src/brokers/base.py` instead of creating new HTTP clients
   - Do static lookups (account IDs, profiles) in the session getter and return them in the payload
   - Ask the operator through `await interaction.ask(prompt)`, never `input()`

### Browser Automation Pattern (Wells Fargo, Chase)

For brokers requiring browser automation, subclass `BrowserBrokerClient` (`src/brokers/browser_utils.py`):

1. **Create a client class** in `src/brokers/{broker}.py`:
   - Implement `_authenticate` (start the browser with `create_browser`, log in, set `_page` and `_is_authenticated`) and `_trade_impl`, plus `get_holdings`
   - The base class gives you the async context manager (`__aenter__`/`__aexit__` closes the browser), lazy authentication, a trade lock so one browser drives one order at a time, a 120s order timeout that starts after the login, and an `authenticate(name, progress)` method for the spec's `authenticate` hook
   - `HEADLESS` and `BROWSER_PATH` configure the browser; read headless through `headless_from_env(default=...)`

2. **Module functions**: the session payload holds the client, and the functions delegate to it (see `src/brokers/wellsfargo.py`):
   ```python
   async def wellsfargoGetHoldings(session, ticker=None):
       return await session["client"].get_holdings(ticker)

   async def wellsfargoTrade(session, side, qty, ticker, price):
       return await session["client"].trade(side, qty, ticker, price)

   async def get_wellsfargo_session():
       client = WellsFargoClient(
           username=os.getenv("WELLSFARGO_USER"),
           password=os.getenv("WELLSFARGO_PASS"),
           headless=headless_from_env(default=False),
       )
       return {"client": client}
   ```
   The `BrokerSpec` also names `authenticate="brokers.wellsfargo:wellsfargoAuthenticate"`, which the TUI's "Auth Browsers" button runs.

3. **Browser automation best practices**:
   - Set `self._page` early in authentication flow to prevent `None` errors
   - Prompt the operator for anti-bot challenges/CAPTCHAs through `interaction.ask`
   - Verify both URL and page title for successful login (not just one)
   - Handle re-authentication after puzzle solving
   - A timeout after the order was submitted is not evidence it failed: let it raise, never return `False`

### Registering the broker

1. **Add ONE `BrokerSpec(...)` to the `_SPECS` tuple in `src/brokers/registry.py`** (single source of truth — ADR 0004):
   - `name`, `credentials` (each `Credential(env, label, required=True)`, which is also the setup prompt), `rate_limit` (requests per second), and the lazy `"module:symbol"` refs `trade`, `holdings`, `session_getter` and optionally `validate`, `authenticate`, `health`, `setup`
   - `session_key` is derived from the name (`name.lower()`), and `session_getter` must be `brokers.<session_key>:get_<session_key>_session` (`tests/test_broker_registry.py` checks it)
   - Optional: `credential_alternatives` (env sets that each satisfy the credential check, like Webull's `WEBULL_PROFILES`), `paces_own_requests`, and the flags `requires_mfa`, `supports_fractional`, `account_scoped` (one flag: trade fn takes `account_id`, session publishes `account_ids`), `enabled`, `notes`
   - The session manager, rate limiter, setup wizard, `health`, the CLI/TUI and the engine (`resolve_enabled_brokers` in `src/execution/engine.py`, which builds a `ResolvedBroker` from each spec) all derive from the spec: no `BrokerConfig`, no `BROKER_LIMITS` table and no setup dict to edit

2. **Add the broker to the RSA domain's tables**: `BROKER_PROFILES` in `src/rsa_domain/sweep.py` and, if chat recaps name it, `BROKER_ALIAS_MAP` in `src/rsa_domain/recap.py`. `tests/test_sweep.py` holds both to the registry's enabled brokers.

The agentic MCP server for the new broker needs no new files — the generic
`python -m agentic.broker <Name>` entrypoint serves any broker in the registry.

## Supported Brokers

The following 13 brokers are currently integrated and enabled (canonical order = `_SPECS` order in `src/brokers/registry.py`, which is also the fan-out order):

| Broker | Auth Method | Required Env Vars | MFA/Special Notes |
|--------|-------------|-------------------|-------------------|
| **Robinhood** | Username/Password | `ROBINHOOD_USER`, `ROBINHOOD_PASS`, `ROBINHOOD_MFA` | Device-approval push, not a TOTP prompt; approve promptly, the window can be under a minute. `account_scoped` since 2026-09-03 (ADR 0007), so `--account Robinhood:<id>` targets one account |
| **Tradier** | API Token | `TRADIER_ACCESS_TOKEN` | Simple token auth |
| **TastyTrade** | OAuth 2.0 | `TASTY_CLIENT_SECRET`, `TASTY_REFRESH_TOKEN`, optional: `TASTY_CLIENT_ID` | SDK-based (`tastytrade`); `./stockshotgun setup` runs a guided OAuth flow (`brokers/tastytrade_setup.py`); `account_scoped` |
| **Public** | API Token | `PUBLIC_API_SECRET` | Simple token auth |
| **Firstrade** | Username/Password | `FIRSTRADE_USER`, `FIRSTRADE_PASS`, `FIRSTRADE_MFA` | Requires MFA code |
| **Fennel** | Personal Access Token | `FENNEL_ACCESS_TOKEN` | Get from Fennel dashboard; `account_scoped` (one gated leg per live order) |
| **Schwab** | OAuth 2.0 | `SCHWAB_API_KEY`, `SCHWAB_API_SECRET`, `SCHWAB_CALLBACK_URL`, `SCHWAB_TOKEN_PATH` | Token cached in `tokens/` |
| **BBAE** | Username/Password | `BBAE_USER`, `BBAE_PASS` | May require CAPTCHA/OTP |
| **SoFi** | Username/Password | `SOFI_USER`, `SOFI_PASS`, optional: `SOFI_TOTP` | No SDK. Holdings and orders go over `curl_cffi` with `impersonate="chrome"` (TLS fingerprint); zendriver runs once per process to log in and harvest cookies to `tokens/sofi_cookies.pkl` |
| **Webull** | Official OpenAPI (signed key) | `WEBULL_APP_KEY`, `WEBULL_APP_SECRET` (or `WEBULL_PROFILES` JSON for multiple logins), optional: `WEBULL_API_REGION`, `WEBULL_API_ACCOUNT_IDS`, `WEBULL_TRADING_SESSION`, `WEBULL_TOKEN_REFRESH_DAYS` | Needs a verified trade token per login: `./stockshotgun webull-token` |
| **Wells Fargo** | Browser automation | `WELLSFARGO_USER`, `WELLSFARGO_PASS` | Zendriver; may need manual CAPTCHA |
| **Chase** | Browser automation | `CHASE_USER`, `CHASE_PASS` | Zendriver via `browser_utils`; `ChaseClient(BrowserBrokerClient)` |
| **Fidelity** | Browser login, then HTTP | optional: `FIDELITY_USER`, `FIDELITY_PASS` (used only to log in) | Session reused headlessly from a cookie jar, which is what makes it "configured". A dead jar re-logs in headlessly with the credentials once per process, approved by a tap in the Fidelity app; `./stockshotgun fidelity-login` is the manual login |

All 13 brokers support both `Trade` and `GetHoldings`. Ten also expose a `Validate`
function (all but Fennel, Wells Fargo, and Chase) — `resolve_validate()`
returns `None` for those, and `validate_targets(...)` lets them pass through
pre-flight.

Account scoping: Robinhood, TastyTrade and Fennel are account-scoped (`account_scoped`);
the other ten are account-blind and are dispatched
one blind leg.

## Common Patterns

### Complete Broker Function Template

An API broker modeled on `src/brokers/tradier.py`. The registry wrapper has already fetched the session, skipped an unconfigured broker and spent the rate-limit slot, so the function only talks to the broker:

```python
from .base import http_client, normalize_qty


async def myBrokerTrade(session, side, qty, ticker, price):
    """True: the order was placed. False: the broker definitely refused it.
    Raise when the outcome is unknown (a timeout after submit)."""
    token = session.get("token")
    account_ids = session.get("account_ids", [])
    if not account_ids:
        print("No MyBroker accounts found.")
        return False

    placed = 0
    for account_id in account_ids:
        response = await http_client.post(
            f"https://api.mybroker.example/v1/accounts/{account_id}/orders",
            data={"symbol": ticker, "side": side, "quantity": normalize_qty(qty)},
            headers={"Authorization": f"Bearer {token}"},
        )
        if response.status_code == 200:
            placed += 1
        else:
            print(f"Error placing order on account {account_id}: {response.text}")
    return placed > 0


async def myBrokerGetHoldings(session, ticker=None):
    """{account_id: [{"symbol", "quantity", ...}]}; {} when nothing is held.
    Raise when any account cannot be read: the sweep reads a missing account
    as 0 shares."""
    ...
```

This loops over the accounts itself because it is an account-blind broker; an account-scoped broker takes an `account_id` keyword and places exactly one order for it.

### Wrapping Blocking SDK Calls
```python
import asyncio

# Bad: Blocks event loop
result = blocking_sdk_call(arg1, arg2)

# Good: Runs in thread pool
result = await asyncio.to_thread(blocking_sdk_call, arg1, arg2)

# For methods
result = await asyncio.to_thread(object.method, arg1, kwarg=value)
```

### Session Initialization
```python
async def get_mybroker_session():
    """The login: no arguments, returns the payload. The session manager
    runs it once per process and caches the result."""
    token = os.getenv("MYBROKER_TOKEN")
    account_ids = await fetch_accounts(token)  # static lookups happen here
    print(f"✓ MyBroker initialized ({len(account_ids)} accounts)")
    return {"token": token, "account_ids": account_ids}
```

## Important Files and Locations

- `.env` - Credentials (NEVER commit, in .gitignore)
- `tokens/` - OAuth tokens and session cookie jars (Schwab, Webull, SoFi, Fidelity)
- `logs/` - The SQLite store (`automation.sqlite3`), proposals database, audit log and MCP tool-call logs
- `.venv/` - Virtual environment (`uv sync` creates it; use `.venv/bin/python` for tests)
- `pyproject.toml` + `uv.lock` - Python dependencies (no `requirements.txt`)
- `stockshotgun` - Root launcher shim that puts `src/` on `sys.path`
- `scripts/verify.sh` - mypy + py_compile + plugin manifest + `--help` smoke gate

`.env`, `tokens/` and `logs/` are all resolved by `src/settings.py` from the project root, never from the working directory.

### Environment Variables

The application uses environment variables for configuration, stored in `.env` file:

**Global Settings:**
- `HEADLESS` - Browser headless mode for the zendriver brokers. `browser_utils.create_browser` defaults to `true`, but the Wells Fargo and Chase session getters read it with a `false` default (`headless_from_env(default=False)`) — so those two run headed unless `HEADLESS=true`
- `BROWSER_PATH` - Override the Chrome/Chromium binary zendriver launches
- `SEC_USER_AGENT` - Required by the SEC EDGAR split scan (a name and a contact address)

**State and safety settings** (read where they are used; the safety ones raise on a malformed value rather than falling back):
- `SSG_DB_PATH` - The SQLite store; must be absolute when set (see Store path below)
- `SSG_STATE_DIR` - Directory for the proposals database and audit log (default `logs/`)
- `SSG_MCP_LOG_DIR` - Directory for per-day MCP tool-call logs (default `logs/`)
- `SSG_MAX_ORDER_USD` (default 500) and `SSG_MAX_DAILY_USD` (default 2000) - The dollar caps. A live order with no limit price is refused; only a dry run may omit it, and it is then estimated at $0
- `SSG_CIRCUIT_THRESHOLD` (default 3) and `SSG_CIRCUIT_COOLDOWN_S` (default 600) - Circuit breaker
- `SSG_FROZEN_TICKERS` - Comma-separated tickers whose orders the gate rejects
- `SSG_LOG_VERBOSITY` - The TUI log filter: `quiet`, `normal` or `verbose`
- `SSG_AGENTIC_SMOKE_ONLY=1` - An MCP entrypoint prints its health and exits instead of serving stdio

**Broker Credentials:** (see Supported Brokers table for complete list)
- Each broker requires specific environment variables for authentication; each `BrokerSpec.credentials` entry is also the setup prompt
- `FIDELITY_USER`, `FIDELITY_PASS` - used only to log in: by the headless push login when the stored cookie jar is dead, and by `./stockshotgun fidelity-login`; the ordinary read and order paths run off the jar, not the credentials
- Use `./stockshotgun setup` to interactively configure credentials; it leaves every `.env` line it does not own alone
- Never commit `.env` file - it's in `.gitignore`

### Key Dependencies

Pinned in `pyproject.toml` (source of truth — update there, not here):

- **urwid** (3.0.5) - Terminal UI framework for the TUI mode
- **python-dotenv** (1.2.1) - Environment variable management from `.env` file
- **pyotp** (2.9.0) - One-time password (MFA/2FA) support
- **httpx[http2]** (0.28.1) - Modern async HTTP client with HTTP/2 support
- **zendriver** (0.16.0) - Browser automation (Chrome DevTools Protocol): Wells Fargo and Chase per call, SoFi and Fidelity for session minting only
- **selectolax** (>=0.4.7) - HTML parsing (replaced beautifulsoup4)
- **curl-cffi** (0.16.2) - HTTP client with TLS fingerprint spoofing (SoFi, Fidelity)
- **mcp** (>=1.27.1) - MCP server/client for the agentic router and per-broker servers

Broker-specific SDKs:
- **tastytrade** (12.0.2) - TastyTrade API client
- **firstrade** (0.0.38) - Firstrade API client
- **schwab-py** (1.5.1) - Schwab OAuth and trading API
- **robin-stocks** (3.4.0) - Robinhood API wrapper
- **bbae-invest-api** (0.1.5) - BBAE broker API

## Notes

- The project requires Python 3.14+ (`requires-python = ">=3.14"`) and uses async/await throughout
- TUI is built with urwid library for terminal interfaces
- Each broker may have different authentication methods (API keys, username/password, OAuth, browser automation)

### Broker-Specific Notes

- **Fennel**: Uses personal access tokens from their dashboard, not email/password authentication
- **BBAE**: Redbridge Securities broker (`bbae_invest_api`); DSPAC, the other Redbridge broker, was removed 2026-11-15. May require CAPTCHA or OTP codes during initial login
- **Schwab**: Uses OAuth with token persistence in `tokens/` directory
- **Webull**: Uses the official Webull OpenAPI, not the retired tedchou12 fork:
  1. Apply in the Webull site's *OpenAPI Management* section (individual applications
     accepted; review takes 1-2 business days and there is no fee beyond normal
     trading commissions). Approval requires a funded account -- the published
     minimum is a $100 net account value plus a discretionary risk/trading-history
     review, and applications have historically been rejected against a higher bar.
  2. Approval issues an **App Key** and **App Secret**; store them as
     `WEBULL_APP_KEY` / `WEBULL_APP_SECRET` via `./stockshotgun setup`.
  3. Run `./stockshotgun webull-token` once. This creates a trade token, Webull
     sends an SMS, and you confirm it in the mobile app under
     Menu -> Messages -> OpenAPI Notifications. The token is then reused
     indefinitely with no per-order PIN.
  4. The token carries an absolute 15-day expiry (an unverified one expires 5
     minutes after creation). Tokens are cached per profile under `tokens/`
     at mode 600. Renewal is automatic: when a verified token is within
     `WEBULL_TOKEN_REFRESH_DAYS` (default 3) of expiring, session init calls
     `/openapi/auth/token/refresh`, which **extends the existing token in
     place** -- the token string is unchanged and its expiry moves to 15 days
     out, so the window is rolling rather than fixed at mint (verified live
     2026-08-29). The result is only written when it comes back verified, so a
     malformed or PENDING reply keeps the working token. If a token does
     lapse, `./stockshotgun webull-token` mints a fresh one via SMS.
  5. Signing is HMAC-SHA256 with a SHA256 body digest. Webull's published docs
     still describe HMAC-SHA1 with an MD5 body digest; that is stale, and the
     server rejects it. The implementation follows their SDK, not their docs.
  6. One approved account holder per key pair. A second Webull login needs its
     own application, its own key pair, and its own SMS-verified token.
     Configure multiple logins as a JSON array in `WEBULL_PROFILES`:
     ```json
     [{"name": "main",   "app_key": "us.xxxx", "app_secret": "yyyy"},
      {"name": "second", "app_key": "us.xxxx", "app_secret": "yyyy"}]
     ```
     Per-profile `region`, `account_ids`, and `trading_session` keys override
     the globals. Tokens are stored per profile at
     `tokens/webull_openapi_<name>.json`, and `webull-token` mints every
     profile that needs one (each sends its own SMS). Trades and holdings fan
     out across all accounts of all logins; with more than one login, holdings
     are keyed `profile:account_id` so identical account ids never collide.
     A single flat `WEBULL_APP_KEY`/`WEBULL_APP_SECRET` pair still works and
     is treated as one profile named `default`, which also adopts the older
     `tokens/webull_openapi.json` token file.
  7. `WEBULL_TRADING_SESSION` picks which sessions an order may route into:
     `CORE` (regular hours only), `ALL` (includes extended hours, the default),
     or `NIGHT`. **Webull only accepts a non-CORE session on a LIMIT order** --
     a market order sent with `ALL` or `NIGHT` is rejected with
     `OPENAPI_PARAM_ERR`, so market orders are pinned back to `CORE`
     automatically. Pass a limit price to actually trade extended hours.
- **Wells Fargo**: Uses browser automation (Zendriver) instead of API:
  - Requires `WELLSFARGO_USER` and `WELLSFARGO_PASS` environment variables
  - Runs headed unless `HEADLESS=true` (its session getter defaults it to headed)
  - May require manual anti-bot/CAPTCHA solving in non-headless mode
  - `WellsFargoClient` subclasses `BrowserBrokerClient` (browser_utils.py), which owns the lazy browser, the trade lock and the order timeout
  - Automatically discovers multiple accounts (WELLSTRADE, IRAs) from single login
  - Browser session is cached for the life of the logged-in browser and dropped with it
- **Chase**: Also zendriver-based, built on the shared `src/brokers/browser_utils.py` helpers:
  - Requires `CHASE_USER` and `CHASE_PASS`
  - `ChaseClient` subclasses `BrowserBrokerClient` like Wells Fargo; runs headed unless `HEADLESS=true`
  - Order status is read from Chase's own codes (`FULLY_EXECUTED` / `PARTIALLY_EXECUTED` = filled)
- **Fidelity**: HTTP-first, with the browser as a login tool rather than a runtime dependency:
  - No public retail trading API, so holdings and orders go over `curl_cffi` with
    `impersonate="chrome"`, the same approach SoFi uses. Fidelity serves an Akamai bot-detection
    sensor, so the TLS fingerprint is load-bearing — plain `httpx` is not a substitute
  - `FIDELITY_USER` and `FIDELITY_PASS` are optional and consumed only by a login. A login
    writes a cookie jar and a cached CSRF token/body template under `tokens/` at mode 600;
    every later call reuses those, and the jar (or the credentials, before the first login) is
    what counts as Fidelity being configured
  - The browser is otherwise touched only for a headless CSRF re-harvest when a call comes back
    `403` or bounces to `/prgw/`. That path uses no credentials, so it is safe unattended
  - When the re-harvest also fails the jar is dead. If the credentials are set, ONE headless
    login per process fills them, chooses Fidelity's push-notification 2FA option, prints that
    an approval was sent to the phone, and waits (bounded) for the operator to tap Approve in the
    Fidelity app; it then saves the jar and context and retries the read once. It never
    answers an SMS or authenticator code, and the session probe (`fidelityAuthenticate`) never
    starts it
  - Every other outcome (no credentials, no push option, rejected credentials, no tap in time,
    the per-process attempt already spent) fails loudly, telling the operator to run
    `./stockshotgun fidelity-login` (headed, interactive). It never degrades to an empty
    holdings list, which the post-split sweep would read as a state to act on
  - Authentication checks test `urlsplit(url).path`, never the whole URL: the logged-out bounce
    keeps the original destination in `AuthRedUrl`, so a substring test on the full URL reads a
    redirect as success
  - `trade()` never auto-retries a `placeOrder`. A timeout is not evidence the order failed to
    reach Fidelity; the leg fails with a distinct reason for the operator to reconcile, because a
    silent duplicate sell is the worst failure the post-split sweep can suffer

## Agent plugin (`plugin/`)

The agent-facing half of this repo ships as an [Agent Plugins](https://agent-plugins.org)
1.0.0 package at `plugin/`, installable straight from the repo via
`.claude-plugin/marketplace.json`.

- `plugin/skills/rsa-operator/` — the RSA operator skill plus its reference workflows
  (`review.md`, `sweep.md`, `status.md`) and judgment docs
  (`fractional-treatment.md`, `broker-settlement.md`).
- `plugin/plugin.json` + `plugin/mcp.json` — portable manifests. `plugin/.claude-plugin/plugin.json`
  + `plugin/.mcp.json` — Claude Code equivalents. Both pairs must agree; a test enforces it.
- The router is launched with an explicit `cwd`, not a `bash -lc "cd ..."` wrapper.

**The boundary (ADR 0006, `ISA.md`): the app is hands and ledger, the skill is the brain.**
Judgment — whether a split's terms round fractional shares up at the beneficial-owner
level, whether a signal clears thresholds, when to sell — lives in skill prose. It does
NOT get implemented in `src/`. `src/rsa_domain/signals/nasdaq.py` stays a mechanical fetch/parse
layer and never learns what a good play is. The RSA tools the skill calls (`scan_signals`, `run_sweep`, `sell_arrived`, `record_rsa_trade`, and the rest) are `src/agentic/router/rsa_tools.py` over `RsaService` in `src/rsa_domain/service.py`.

Because the skill's reference docs describe this codebase's own tool contract, they can
drift silently. `tests/test_plugin_package.py` is the guard: it validates the manifests,
checks Agent Skills frontmatter conformance, asserts no personal or host-specific content
leaked into the public package, and verifies every repo path and script the docs name
actually exists. Full design: `specs/rsa-agent-plugin.md`.

**Store path:** `settings.store_path()` in `src/settings.py` resolves the SQLite store. Unset,
it is `logs/automation.sqlite3` under the project root (not the working directory), so the
CLI and TUI always land in the same database. `SSG_DB_PATH` overrides it and must be
absolute: a relative value, or an unexpanded `${...}` placeholder, raises `ValueError`
rather than guessing. The CLI's `--db-path` defaults to that same resolution. The plugin's
`mcp.json` does NOT declare `SSG_DB_PATH`: the router inherits it from its parent
environment, because an unset `"${SSG_DB_PATH}"` passthrough reaches the process as a
literal placeholder and the guard then refuses to start.

## Agent skills

### Issue tracker

Issues live in GitHub Issues (`DrCrinkle/StockShotGun`). See `docs/agents/issue-tracker.md`.

### Triage labels

Default label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout — `CONTEXT.md` at root + `docs/adr/`. See `docs/agents/domain.md`.
