"""Helpers shared by more than one CLI handler module.

Anything used by 2+ of cli.sweep / cli.batch / cli.automate / cli.trade (or by
those plus the inline handlers left in main.run_cli) lives here so the handler
modules never need to import from each other in a way that creates a cycle.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
import settings
import sys
from typing import Any, NoReturn

from brokers import registry, session_manager  # type: ignore[import-untyped]
from brokers.registry import broker_functions_map  # type: ignore[import-untyped]

# Per-broker functions derived from the broker registry (ADR 0004).
BROKER_FUNCTIONS = broker_functions_map()
from rsa_domain.service import RsaService  # type: ignore[import-untyped]
from cli.submission import (
    Order,
    OrderOutcome,
    OrderRefused,
    Submission,
    submit_orders,
    tally,
)
from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
)
from execution.engine import AccountTargetError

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
            from execution.engine import ExecutionEngine

            _engine = ExecutionEngine.from_all_brokers()
        return _engine


@dataclass(frozen=True)
class Brokerage:
    """What an order run touches outside the process: the engine, and the
    broker sessions it must find initialized. Handlers take one so a test can
    hand in a fake instead of patching module globals."""

    engine: Any
    init_sessions: Callable[[list[str]], Awaitable[Any]]


async def _init_live_sessions(brokers: list[str]) -> Any:
    # Looked up per call, not bound once, so the session manager stays the
    # single owner of that entry point.
    return await session_manager.initialize_selected_sessions(brokers)


async def live_brokerage() -> Brokerage:
    """The real engine and session manager."""
    return Brokerage(engine=await get_engine(), init_sessions=_init_live_sessions)


def store_path(args) -> str:
    """The SQLite store a command reads and writes: `--db-path`, else `settings`."""
    return getattr(args, "db_path", None) or settings.store_path()


def _raise_parser_error(parser, message, context) -> NoReturn:
    if context.output_format != "json":
        parser.print_usage(sys.stderr)
    raise CliRuntimeError(
        f"{parser.prog}: error: {message}",
        ExitCode.INVALID_ARGS,
    )


def _default_brokers_for_trade():
    brokers = []
    for broker_name in registry.enabled_names():
        if broker_name in BROKER_FUNCTIONS and "trade" in BROKER_FUNCTIONS[broker_name]:
            brokers.append(broker_name)
    return brokers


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


class MessageSink:
    """Where a CLI order run's progress lines go: stdout in text mode, the
    JSON envelope's `messages` in JSON mode, so a piped or unattended run
    still carries every line."""

    def __init__(self, context: Any) -> None:
        self._json = context.output_format == "json"
        self.lines: list[str] = []

    def __call__(self, message: str) -> None:
        if not message:
            return
        if self._json:
            self.lines.append(message)
        else:
            print(message)


async def submit(
    orders: list[Order],
    *,
    brokerage: Brokerage,
    context: Any,
    store_path: str,
    messages: MessageSink,
    on_executed: Callable[[OrderOutcome], None] | None = None,
) -> Submission:
    """Run `orders` through the submission flow for a CLI command.

    The CLI stops at the first execute-time rejection and fails the command;
    a gate refusal at propose time fails it before anything executes.
    """
    try:
        submission = await submit_orders(
            orders,
            engine=brokerage.engine,
            init_sessions=brokerage.init_sessions,
            store_path=store_path,
            dry_run=bool(context.dry_run),
            emit=messages,
            stop_on_rejection=True,
            on_executed=on_executed,
        )
    except OrderRefused as refused:
        raise _refusal_error(refused, len(orders)) from refused.cause

    rejected = submission.rejection
    if rejected is not None:
        execution = rejected.execution or {}
        completed = submission.completed
        raise CliRuntimeError(
            f"Execution rejected by enforcement gate "
            f"({execution.get('reason')}): {execution.get('detail')}",
            ExitCode.FULL_BROKER_FAILURE,
            details={
                "reason": execution.get("reason"),
                "detail": execution.get("detail"),
                "proposal_id": (rejected.proposal or {}).get("proposal_id"),
                "brokers": rejected.validated,
                "ticker": rejected.order.ticker,
                "qty": rejected.order.quantity,
                "price": rejected.order.price,
                "action": rejected.order.action,
                # Orders that ran before the rejection are not lost from the
                # error output.
                "completed_results": tally(completed),
                "completed_orders": len(completed),
            },
        )
    return submission


def _refusal_error(refused: OrderRefused, order_count: int) -> CliRuntimeError:
    order, cause = refused.order, refused.cause
    if isinstance(cause, AccountTargetError):
        # The operator named an account the broker cannot target yet: their
        # input was refused before anything was minted.
        return CliRuntimeError(str(cause), ExitCode.INVALID_ARGS)
    reason = cause.reason
    return CliRuntimeError(
        f"Order rejected by enforcement gate ({reason}): {cause}",
        ExitCode.INVALID_ARGS,
        details={
            "reason": reason,
            "order_count": order_count,
            "brokers": list(order.brokers),
            "ticker": order.ticker,
            "qty": order.quantity,
            "price": order.price,
            "action": order.action,
        },
    )


def print_summary(results: dict[str, Any]) -> None:
    print(f"\n{'=' * 60}")
    print("🎯 Total Results:")
    print(f"  ✅ Successful brokers: {results['successful']}")
    print(f"  ❌ Failed brokers: {results['failed']}")
    if results["skipped"] > 0:
        print(f"  ⚠️  Skipped brokers: {results['skipped']}")
    print(f"{'=' * 60}")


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

    Without ``split_ratio`` the terms come from a staged signal
    (`RsaService.split_terms`). Never silent: if the ledger is skipped, say
    why and say how to fix it. Never raises: the order is already placed.
    Returns the engine's result dict, or None when nothing was recorded.
    """
    if action != "buy":
        return None
    if execution.get("dry_run") or execution.get("rejected"):
        return None
    if not any(leg.get("ok") for leg in execution.get("results", [])):
        return None

    resolved_date = None
    signal_id = None
    try:
        if not split_ratio:
            terms = RsaService(engine.store_path).split_terms(ticker, date.today())
            if terms is not None:
                split_ratio = terms.ratio
                resolved_date = terms.expected_split_date
                signal_id = terms.signal_id

        if not split_ratio:
            respond(
                f"⚠ {ticker} NOT recorded in the RSA ledger: no split ratio. "
                f"The sweep cannot sell what it cannot see. "
                f"Re-run with --split-ratio (e.g. --split-ratio 1:100), or ingest "
                f"the recap so a buy signal supplies it."
            )
            return None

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
        respond(f"⚠ {ticker} not added to the RSA ledger: {result.get('error')}")
    return result
