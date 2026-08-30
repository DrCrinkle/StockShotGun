"""Helpers shared by more than one CLI handler module.

Anything used by 2+ of cli.sweep / cli.batch / cli.automate / cli.trade (or by
those plus the inline handlers left in main.run_cli) lives here so the handler
modules never need to import from each other in a way that creates a cycle.
"""

import asyncio
import os
import sys
from typing import Any, NoReturn

from brokers import session_manager, BrokerConfig  # type: ignore[import-untyped]
from brokers.registry import broker_functions_map  # type: ignore[import-untyped]
from enforcement import GateError

# Per-broker functions derived from the broker registry (ADR 0004).
BROKER_FUNCTIONS = broker_functions_map()
from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
)

_engine: Any = None
_engine_lock = asyncio.Lock()


async def get_engine() -> Any:
    """Lazy singleton ExecutionEngine for the CLI (ADR 0006).

    Built on demand so import-time side effects stay zero — CLI importers
    that never run a buy/sell don't pay the broker-discovery cost. Imported
    from `execution`, not `agentic`, per the ADR's canonical home.
    """
    global _engine
    async with _engine_lock:
        if _engine is None:
            from execution import ExecutionEngine

            _engine = ExecutionEngine.from_all_brokers()
        return _engine


def reset_engine() -> None:
    """Tests call this between cases to force a fresh engine. Not part of the
    documented CLI path."""
    global _engine
    _engine = None


def _raise_parser_error(parser, message, context) -> NoReturn:
    if context.output_format != "json":
        parser.print_usage(sys.stderr)
    raise CliRuntimeError(
        f"{parser.prog}: error: {message}",
        ExitCode.INVALID_ARGS,
    )


def _default_brokers_for_trade():
    brokers = []
    for broker_name in BrokerConfig.get_all_brokers():
        if broker_name in BROKER_FUNCTIONS and "trade" in BROKER_FUNCTIONS[broker_name]:
            brokers.append(broker_name)
    return brokers


def _credentials_present_for_broker(broker_name: str) -> bool:
    # Webull credentials may arrive as a WEBULL_PROFILES array instead of the
    # flat single-login pair the registry lists.
    if broker_name == "Webull" and (os.getenv("WEBULL_PROFILES") or "").strip():
        return True

    required_env_vars = BrokerConfig.get_env_vars(broker_name)
    return all(os.getenv(var) for var in required_env_vars)


def _mock_order_status(order):
    return {
        "successful": len(order["selected_brokers"]),
        "failed": 0,
        "skipped": 0,
        "status": {
            "successful": list(order["selected_brokers"]),
            "failed": [],
            "skipped": [],
        },
    }


def _mock_batch_results(orders):
    statuses = []
    successful = 0
    for order in orders:
        status = _mock_order_status(order)
        successful += status["successful"]
        statuses.append(status["status"])
    return {
        "successful": successful,
        "failed": 0,
        "skipped": 0,
        "statuses": statuses,
    }


def _leg_label(broker: str, account_id: str | None) -> str:
    """Render one leg's broker label.

    `"Broker"` when `account_id` is `"primary"`, empty, or `None`; otherwise
    `"Broker:account_id"`. This keeps today's single-account-per-broker output
    byte-identical to the pre-ADR-0006 `order_processor`/`execute_via_router`
    shape (which never had an account_id concept), while surfacing real
    multi-account fan-out (ADR 0001) once brokers report more than one leg.
    """
    if not account_id or account_id == "primary":
        return broker
    return f"{broker}:{account_id}"


def render_execution_result(execution: dict[str, Any]) -> dict[str, Any]:
    """Translate one `ExecutionEngine.execute_order` result into the legacy
    `order_processor`-shaped dict `{successful, failed, skipped, statuses}`
    consumed by `cli_runtime.compute_trade_exit_code` and the CLI/TUI
    printers.

    Pure function — no I/O, no engine imports. The engine's native dict is
    the contract (see docs/adr/0006-execution-engine-as-core.md Decision §3):

        {"ticker", "side", "qty", "dry_run",
         "results": [{"broker", "account_id", "ok", "dry_run",
                       "idempotency_key", "reason", "detail"}, ...],
         "success_count", "failure_count"}

    or the rejection variant (gate refused at execute time, e.g. proposal not
    found / expired / dry_run mismatch):

        {"proposal_id", "dry_run", "results": [], "success_count": 0,
         "failure_count": 0, "rejected": True, "reason", "detail"}

    Semantics pinned by ADR 0006 Task 1 (do not change without updating the
    ADR):

    1. Counts are per-LEG, not per-broker — a broker with 2 accounts (e.g.
       taxable + IRA) contributes 2 to `successful`/`failed`. This is the
       ADR's announced multi-account behavior change (ADR 0001 finally holds
       for the main CLI/TUI, not just the agent path).
    2. Each leg renders via `_leg_label`: bare broker name when
       `account_id` is `"primary"`/empty/`None`, `"Broker:account_id"`
       otherwise.
    3. `action` in the status entry comes from `execution["side"]` (`None`
       when absent, as in the rejection variant, which carries no order
       params — those live on the Proposal, not the rejection dict).
    4. Rejection variant: `results` is always `[]` on rejection (the gate
       refused before any leg was dispatched), so there are no legs to
       count — `successful=0, failed=0, skipped=0`. The rejection carries no
       broker/account list to derive a fabricated skip count from, so we
       render the honest zero rather than inventing one. `reason` (and
       `detail`) are carried into the single status entry instead, so callers
       can still surface *why* nothing happened. Note: the all-zeros
       rendering means `compute_trade_exit_code` would return SUCCESS for a
       bare rejection — callers MUST branch on `execution['rejected']` and
       raise before rendering (see run_trade for the pattern).
    5. `ok=True` legs -> `successful`; `ok=False` legs -> `failed`. The engine
       has no third "skipped" leg state at execute time — leg failures
       (breaker-open, gate rejection, broker error) all come back as
       `ok=False` with a `reason` describing which. Skips happen only at
       *propose* time (`propose_order`'s `skipped_brokers` — accounts/brokers
       that never made it into the proposal at all) and are out of scope for
       this function; `skipped` is therefore always 0 for a single rendered
       execution.
    6. `dry_run` does not alter shape or counts — a dry-run execution renders
       identically to the equivalent live one.
    """
    legs = execution.get("results") or []

    successful: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []

    for leg in legs:
        label = _leg_label(leg.get("broker", ""), leg.get("account_id"))
        if leg.get("ok"):
            successful.append(label)
        else:
            failed.append(label)

    status: dict[str, Any] = {
        "ticker": execution.get("ticker"),
        "action": execution.get("side"),
        "successful": successful,
        "failed": failed,
        "skipped": skipped,
    }
    if execution.get("rejected"):
        status["reason"] = execution.get("reason")
        status["detail"] = execution.get("detail")

    return {
        "successful": len(successful),
        "failed": len(failed),
        "skipped": len(skipped),
        "statuses": [status],
    }


def extract_discovery_skips(proposal: dict[str, Any]) -> list[dict[str, str]]:
    """Pull the account-discovery skips out of a `propose_order` result.

    The engine drops a broker whose `multi_account=True` session yields no
    real account_ids (ADR 0007's guard — typically an expired token, since
    several session initializers swallow an auth failure into
    `sessions[key] = None`) and reports it in `skipped_brokers` rather than
    aborting the whole order. That is only half a fix: a returned field is
    silent unless the calling surface renders it, and a broker dropped from a
    real-money fan-out with no trace is exactly the silent degradation the
    raise used to prevent. Every propose call site must surface these.

    `skipped_brokers` also carries the enforcement gate's own pre-existing
    skips (insufficient settled cash, breaker open, ...), which surfaces
    already handle; only `account_discovery_failed` entries come back here.
    """
    return [
        {
            "broker": s.get("broker", ""),
            "reason": s.get("detail") or s.get("reason", ""),
        }
        for s in (proposal.get("skipped_brokers") or [])
        if s.get("reason") == "account_discovery_failed"
    ]


def gate_error_to_exit_code(e: GateError) -> int:
    """Map a GateError reason to a stable exit code for main.py. Codes match
    the `cli_runtime.ExitCode` enum where possible.
    """
    # INVALID_ARGS = 2 in cli_runtime — that's where every gate rejection
    # currently lands. Per-reason mapping (per-day limit vs per-order vs
    # freeze) can be enriched in v0.3 if the operator needs more granular
    # exit codes.
    return 2


def aggregate_execution_results(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum counts and concatenate `statuses` across multiple
    `render_execution_result` outputs — used by batch/automate/TUI
    multi-order paths that execute more than one order per invocation.
    """
    successful = 0
    failed = 0
    skipped = 0
    statuses: list[dict[str, Any]] = []

    for result in rendered:
        successful += int(result.get("successful", 0))
        failed += int(result.get("failed", 0))
        skipped += int(result.get("skipped", 0))
        statuses.extend(result.get("statuses", []))

    return {
        "successful": successful,
        "failed": failed,
        "skipped": skipped,
        "statuses": statuses,
    }


def _iso_split_date(value: str | None, today: Any = None) -> str | None:
    """Normalise a buy signal's MM/DD target date to ISO YYYY-MM-DD.

    `buy_signals.target_date` is stored MM/DD (that is how recaps write it) but
    `record_rsa_trade` validates `expected_split_date` as ISO and rejects
    anything else, so an unconverted signal date fails the whole ledger write.
    `calendar_signals.effective_date` is already ISO and passes through.

    The year is inferred: a MM/DD more than ~6 months behind today is read as
    next year's date, so a January split resolved in December lands correctly.
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None

    from datetime import date as _date, timedelta

    try:  # already ISO
        return _date.fromisoformat(text).isoformat()
    except ValueError:
        pass

    parts = text.split("/")
    if len(parts) != 2:
        return None
    try:
        month, day = int(parts[0]), int(parts[1])
    except ValueError:
        return None

    now = today or _date.today()
    for year in (now.year, now.year + 1):
        try:
            candidate = _date(year, month, day)
        except ValueError:
            return None
        if candidate >= now - timedelta(days=180):
            return candidate.isoformat()
    return None


def resolve_split_ratio(ticker: str, automation_store_path: str) -> tuple[str | None, str | None, int | None]:
    """Look up a pending buy signal's split ratio for ``ticker``.

    The CLI knows the ticker and quantity but not the split terms, and
    ``rsa_trades.split_ratio`` is NOT NULL. Recap-ingested buy signals already
    carry ratio + target date, so a staged signal supplies them without asking
    the operator to retype what the recap said.

    Returns ``(split_ratio, expected_split_date, signal_id)``; all None when no
    pending signal matches.
    """
    try:
        from automation_recap import AutomationRecapStore  # type: ignore[import-untyped]
    except ImportError:
        return (None, None, None)

    store = None
    try:
        store = AutomationRecapStore(automation_store_path)
        row = store.conn.execute(
            "SELECT id, ratio, target_date FROM buy_signals "
            "WHERE UPPER(ticker) = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (ticker.strip().upper(),),
        ).fetchone()
        if row is not None and row["ratio"]:
            return (row["ratio"], _iso_split_date(row["target_date"]), row["id"])

        # Second source: the Nasdaq calendar scan. A ticker can be bought
        # straight off a calendar signal without ever being promoted to a buy
        # signal, and calendar_signals.ratio is NOT NULL, so it is a reliable
        # fallback. signal_id is NOT returned here — rsa_trades.signal_id is a
        # buy_signals reference, and pointing it at a calendar_signals row
        # would corrupt that relation.
        calendar = store.conn.execute(
            "SELECT ratio, effective_date FROM calendar_signals "
            "WHERE UPPER(ticker) = ? AND status = 'new' "
            "ORDER BY id DESC LIMIT 1",
            (ticker.strip().upper(),),
        ).fetchone()
        if calendar is not None and calendar["ratio"]:
            return (calendar["ratio"], _iso_split_date(calendar["effective_date"]), None)

        return (None, None, None)
    except Exception:
        return (None, None, None)
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


async def capture_rsa_trade(
    engine: Any,
    *,
    action: str,
    ticker: str,
    execution: dict[str, Any],
    split_ratio: str | None,
    respond: Any,
) -> dict[str, Any] | None:
    """Write the RSA ledger rows for a completed buy.

    ``record_rsa_trade`` has existed on the engine since the agent-capture work
    but only the MCP router ever called it, so every CLI and TUI buy left
    ``rsa_trades``/``rsa_positions`` empty and the sweep could not see the play
    (``status`` reported "No RSA trades on record" after a day of real fills).

    Never silent: if the ledger is skipped, say why and say how to fix it.
    Returns the engine's result dict, or None when nothing was attempted.
    """
    if action != "buy":
        return None
    if execution.get("dry_run") or execution.get("rejected"):
        return None
    if not any(leg.get("ok") for leg in execution.get("results", [])):
        return None

    resolved_date = None
    signal_id = None
    if not split_ratio:
        split_ratio, resolved_date, signal_id = resolve_split_ratio(
            ticker, getattr(engine, "automation_store_path", "")
        )

    if not split_ratio:
        respond(
            f"⚠ {ticker} NOT recorded in the RSA ledger: no split ratio. "
            f"The sweep cannot sell what it cannot see. "
            f"Re-run with --split-ratio (e.g. --split-ratio 1:100), or ingest "
            f"the recap so a buy signal supplies it."
        )
        return None

    try:
        result = await engine.record_rsa_trade(
            ticker=ticker,
            split_ratio=split_ratio,
            execution=execution,
            expected_split_date=resolved_date,
            signal_id=signal_id,
        )
    except Exception as exc:  # ledger failure must never lose a placed order
        respond(f"⚠ {ticker} placed but RSA ledger write failed: {exc}")
        return None

    if result.get("ok"):
        respond(
            f"📒 RSA ledger: trade #{result.get('trade_id')} {ticker} "
            f"{split_ratio} with {result.get('position_count', 0)} position(s)"
        )
    else:
        respond(f"⚠ {ticker} not added to the RSA ledger: {result.get('reason')}")
    return result
