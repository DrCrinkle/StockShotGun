# STOCKSHOTGUN - PROJECT KNOWLEDGE BASE

**Runtime:** Python 3.14 (free-threaded compatible)

## OVERVIEW
Async-first multi-broker trading app for reverse split arbitrage. Submits orders concurrently across 13 brokers via CLI (with JSON envelope output) or TUI (urwid). Uses `uv` for dependency management.

## WHERE TO LOOK
- Layout, architecture and commands: `CLAUDE.md`
- CLI, order submission, execution and RSA layers: `src/AGENTS.md`
- Broker modules and adding one: `src/brokers/AGENTS.md`
- Terminal UI: `src/tui/AGENTS.md`

## CONVENTIONS

**Async-First (MANDATORY):**
- All broker operations must be `async`
- Wrap blocking SDK calls with `asyncio.to_thread()`
- Never call synchronous SDK methods directly in async context

**Rate Limiting (MANDATORY):**
- Broker functions do not call the limiter: the registry wrapper spends one slot per call, paced by the spec's `rate_limit`
- Exception: a spec with `paces_own_requests=True` (Webull) spends a slot per signed request

**Shared Infrastructure:**
- Use `http_client` from `brokers/base.py` (connection pooling, HTTP/2) — never create new clients
- Use `api_cache` for static data (5-min TTL)
- Cache account IDs/profiles during session initialization

**Thread Safety (Python 3.14 no-GIL):**
- All shared state in `base.py` and `session_manager.py` protected by `threading.Lock`
- Asyncio primitives (`asyncio.Lock`) remain for async coordination

**CLI Output:**
- `--output json` → structured JSON envelope via `build_response_envelope()`
- `--non-interactive` → disables TUI, raises `CliRuntimeError` instead of `input()` prompts
- `--request-id` → tracks requests through the pipeline

**Broker Integration Pattern:**
- Each broker module implements: `{broker}Trade`, `{broker}GetHoldings`, `get_{broker}_session`
- Most also implement `{broker}Validate` for pre-trade validation
- Registration: one `BrokerSpec` in `src/brokers/registry.py` (ADR 0004)

## ANTI-PATTERNS (THIS PROJECT)

**Forbidden:**
- Blocking SDK calls without `asyncio.to_thread()` wrapper
- Creating new HTTP clients (use shared `http_client`)
- Committing `.env` file (credentials in plaintext)
- `time.sleep()` or `threading.Event.wait()` anywhere (freezes TUI event loop)

**Deprecated:**
- Webull username/password login (broken Sept 2025; the official OpenAPI replaced it)
- `abc.abstractclassmethod` (use `@classmethod` + `@abstractmethod`)
- `requirements.txt` (use `uv sync` / `pyproject.toml`)

## UNIQUE STYLES

**Dual Interface:**
- `main.py`: No args → TUI mode, args → CLI mode
- Broker code asks for MFA codes through `interaction.ask()`; the TUI answers it with a modal

**Entry Point Shim:**
- Root `stockshotgun` script manually adds `src/` to `sys.path`
- `pyproject.toml` also defines `stockshotgun = "main:main"` console script
- `setup.py` is credential wizard, not build script

**Browser Automation:**
- Wells Fargo and Chase subclass `BrowserBrokerClient` (`browser_utils.py`) and drive a browser on every call
- SoFi and Fidelity use a browser only to log in, then plain HTTP
- `HEADLESS=true/false` controls visibility

## COMMANDS

```bash
# Setup
uv sync                                        # Install deps (requires Python 3.14)
./stockshotgun setup                           # Configure broker credentials (.env)

# Run
./stockshotgun                                 # TUI mode (interactive)
./stockshotgun --mock-brokers --dry-run buy 10 TSLA  # Rehearsal; a live order needs a limit price
./stockshotgun sell 5 AAPL 175.50              # CLI: limit order
./stockshotgun holdings TSLA --broker Robinhood
./stockshotgun buy 10 TSLA 250 --output json   # JSON envelope output
./stockshotgun buy 10 TSLA 250 --non-interactive  # Agent/machine mode

# Validate
bash scripts/verify.sh                         # mypy + py_compile + smoke tests
```

## NOTES

**Security:**
- `.env` contains credentials → NEVER commit (in .gitignore)
- Credentials + session tokens are plaintext at rest (`.env`, `tokens/`)

**Broker-Specific:**
- **Webull**: Official OpenAPI. Signed App Key/Secret plus a trade token verified in the mobile app; token expires after 15 days idle

**Gotchas:**
- Tests: `.venv/bin/python -m pytest -q`
- No CI/CD: run the tests and `scripts/verify.sh` by hand
- `tokens/` holds live sessions; do not read it while exploring
