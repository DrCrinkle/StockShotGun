"""Helpers shared by more than one CLI handler module.

Anything used by 2+ of cli.sweep / cli.batch / cli.automate / cli.trade (or by
those plus the inline handlers left in main.run_cli) lives here so the handler
modules never need to import from each other in a way that creates a cycle.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import settings
import sys
from typing import Any, NoReturn

from brokers import registry, session_manager  # type: ignore[import-untyped]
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
    compute_trade_exit_code,
)
from execution.engine import AccountTargetError

_engine: Any = None
_engine_lock = asyncio.Lock()


async def get_engine() -> Any:
    """Lazy singleton ExecutionEngine for the CLI.

    Built on demand so import-time side effects stay zero — CLI importers
    that never run a buy/sell don't pay the broker-discovery cost.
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


async def _no_sessions(brokers: list[str]) -> None:
    return None


async def brokerage_for(context: Any) -> Brokerage:
    """The brokerage a command runs against: the real engine and session
    manager, or under `--mock-brokers` the mock engine, which reaches no
    broker. The one place that choice is made."""
    if context.mock_brokers:
        from cli.mock import MockEngine

        return Brokerage(engine=MockEngine(), init_sessions=_no_sessions)
    return Brokerage(engine=await get_engine(), init_sessions=_init_live_sessions)


def is_rehearsal(context: Any) -> bool:
    """A dry run or a mock run: nothing is placed, recorded or marked."""
    return bool(context.dry_run or context.mock_brokers)


def run_label(context: Any) -> str:
    """The prefix of an order run's text header."""
    if context.mock_brokers:
        return "MOCK "
    return "DRY RUN " if context.dry_run else ""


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


def check_brokers(names, parser, context, among: list[str] | None = None) -> list[str]:
    """`names` unchanged, once each is one of `among`: the enabled brokers,
    unless a command (setup, health) works on every registered one."""
    known = set(registry.enabled_names() if among is None else among)
    for name in names:
        if name not in known:
            _raise_parser_error(parser, f"Invalid broker specified: {name}", context)
    return list(names)


def selected_brokers(requested, parser, context) -> list[str]:
    """The brokers a command acts on: the ones named, checked, or else every
    enabled broker."""
    if requested:
        return check_brokers(requested, parser, context)
    brokers = registry.enabled_names()
    if not brokers:
        raise CliRuntimeError(
            "No broker credentials configured", ExitCode.CONFIG_CREDENTIAL_MISSING
        )
    return brokers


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
            dry_run=is_rehearsal(context),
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


def render_submission(
    submission: Submission,
    context: Any,
    *,
    nothing_proposed: str | None,
    list_skips: bool = False,
) -> tuple[ExitCode, dict[str, Any]]:
    """A submission's exit code and `results`, with the text-mode tail
    printed: `nothing_proposed` when pre-flight left no order to propose
    (exit 3), else the summary."""
    results = submission.results(list_skips=list_skips)
    text = context.output_format != "json"
    if not submission.proposed:
        if text and nothing_proposed:
            print(nothing_proposed)
        return ExitCode.CONFIG_CREDENTIAL_MISSING, results
    if text:
        print_summary(results)
    return compute_trade_exit_code(results), results


def print_summary(results: dict[str, Any]) -> None:
    print(f"\n{'=' * 60}")
    print("🎯 Total Results:")
    print(f"  ✅ Successful brokers: {results['successful']}")
    print(f"  ❌ Failed brokers: {results['failed']}")
    if results["skipped"] > 0:
        print(f"  ⚠️  Skipped brokers: {results['skipped']}")
    print(f"{'=' * 60}")
