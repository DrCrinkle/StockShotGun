# TUI LAYER KNOWLEDGE BASE

**Location:** `src/tui/`
**Framework:** urwid 3.0.5 (async-enabled)

## OVERVIEW
Interactive terminal interface for concurrent multi-broker order execution and holdings management.
Root AGENTS.md conventions apply; this file documents TUI-only event-loop and input behavior.

## STRUCTURE
```
src/tui/
├── app.py              # Main loop, frame assembly, order queue; submits via orders.submission
├── broker_status.py    # Pure: each broker's status-line state from the order outcomes
├── broker_auth.py      # "Auth Browsers" button: runs each broker's BrokerSpec.authenticate hook
├── input_handler.py    # Modal input dialog behind interaction.ask (MFA, PIN, CAPTCHA text)
├── config.py           # Constants (palette, modal dims)
├── response_handler.py # stdout/stderr → ResponseBox widget with 100ms debounced redraws
├── widgets.py          # Custom urwid: EditWithCallback, ResponseBox
├── holdings_view.py    # Tabular position display
└── __init__.py         # Package marker
```
`main.py` imports `tui.app` only when it launches the TUI (`run_tui()`), so CLI runs never load urwid.

## KEY COMPONENTS

**Operator prompts (`input_handler.py`):**
- Broker code asks with `await interaction.ask(prompt)` (`src/interaction.py`); it never calls `input()`
- `run_tui` installs `tui_input_handler.async_prompt` with `interaction.set_prompt_handler`, so every question shows a modal dialog, and removes it on exit
- `async_prompt` awaits an `asyncio.Future` that the modal's submit/cancel callback resolves, so the event loop keeps running while a question is open; concurrent questions queue and are shown one at a time. Esc or Cancel answers with an empty string
- The TUI never runs unattended: `main` refuses to launch it under `--non-interactive` ("Action is required in --non-interactive mode"). Unattended mode (`interaction.set_unattended(True)`) applies to `--non-interactive` CLI runs and the MCP servers

**Response Redirection (`response_handler.py`):**
- `ResponseWriter` captures all `print()` and log output
- Routes to `ResponseBox` widget with debounced redraws (100ms)
- Drops repeated lines inside a 3 second window and filters by log verbosity (`quiet`/`normal`/`verbose`, from `SSG_LOG_VERBOSITY`, cycled with `V`)
- Prevents flickering during high-volume concurrent order updates

**Order submission (`orders/submission.py`):**
- `submit_all_orders` hands the queued orders to `submit_orders`, the same flow
  the CLI runs, with `stop_on_rejection=False`: an execute-time rejection is
  shown and the remaining orders still execute.
- The broker status line comes from `broker_status` (`queued`, `advance`, `settle`), a pure
  function over the order outcomes (queued -> placed / failed / skipped),
  updated as each order executes. Test it without urwid.
- Broker functions are resolved where they are called
  (`registry.resolve_holdings(name)`), never at import. Adding a broker is
  a `BrokerSpec` in `src/brokers/registry.py` (see src/brokers/AGENTS.md).

**Auth Browsers (`broker_auth.py`):**
- `interactive_auth_brokers()` lists the enabled brokers whose spec names an `authenticate` hook; the hook's work lives in the broker module
- One broker failing to log in fails alone; the others go on

## ANTI-PATTERNS (TUI-SPECIFIC)
- **`time.sleep()` / `threading.Event.wait()`**: Freezes entire interface. Use `asyncio.create_task()` instead
- **`loop.draw_screen()` in tight loop**: Use `ResponseWriter` debounced updates
- **`input()` in broker code**: Use `await interaction.ask(...)`; a raw `input()` would block the event loop
- **Calling `engine.propose_order`/`execute_order` from the TUI**: go through `orders.submission.submit_orders` (a test holds this)

## EVENT LOOP RULES
1. **Never block**: No synchronous waits of any kind
2. **Background tasks**: `asyncio.create_task()` for all broker operations
3. **Draw sparingly**: Let event loop handle natural redraws; force only for modals or critical updates
4. **Resilient loop**: `run_tui` replaces urwid's asyncio exception handler so one broker task's exception is shown in the response box instead of stopping the TUI; only `ExitMainLoop` quits
5. **Robinhood output**: `app.py` redirects `robin_stocks` output through the spec's `redirect_output` hook to prevent console spam
