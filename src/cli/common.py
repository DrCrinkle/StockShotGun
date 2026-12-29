"""What the CLI command handlers share: the brokerage a command runs against,
broker-name checks, the CLI adapter over the order-submission flow, and how
an order run's results render."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import settings
import sys
from typing import Any, NoReturn

from brokers import registry
from orders.shared_engine import configured_brokers, get_engine, init_live_sessions
from orders.submission import (
    BeforeExecute,
    Order,
    OrderOutcome,
    OrderRefused,
    Submission,
    submit_orders,
)
from cli_runtime import (
    CliRuntimeError,
    ExitCode,
    compute_trade_exit_code,
)
from execution.engine import AccountTargetError


async def _every_enabled_broker(brokers: list[str]) -> set[str]:
    """`configured_brokers` for a brokerage that reaches no real broker:
    every broker the registry enables counts as configured, and a name it
    does not enable is not, as live."""
    enabled = set(registry.enabled_names())
    return {b for b in brokers if b in enabled}


@dataclass(frozen=True)
class Brokerage:
    """What an order run touches outside the process: the engine, the
    broker sessions it must find initialized, and which brokers are
    configured at all. Handlers take one so a test can hand in a fake
    instead of patching module globals."""

    engine: Any
    init_sessions: Callable[[list[str]], Awaitable[Any]]
    # Every enabled broker counts as configured unless the brokerage reaches
    # real brokers (`configured_brokers`).
    configured: Callable[[list[str]], Awaitable[set[str]]] = _every_enabled_broker


async def _no_sessions(brokers: list[str]) -> None:
    return None


async def brokerage_for(context: Any) -> Brokerage:
    """The brokerage a command runs against: the real engine and session
    manager, or under `--mock-brokers` the mock engine, which reaches no
    broker. The one place that choice is made."""
    if context.mock_brokers:
        from cli.mock import MockEngine

        return Brokerage(engine=MockEngine(), init_sessions=_no_sessions)
    return Brokerage(
        engine=await get_engine(),
        init_sessions=init_live_sessions,
        configured=configured_brokers,
    )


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


def raise_parser_error(parser, message, context) -> NoReturn:
    if context.output_format != "json":
        parser.print_usage(sys.stderr)
    raise CliRuntimeError(
        f"{parser.prog}: error: {message}",
        ExitCode.INVALID_ARGS,
    )


def invalid_brokers(names, among: list[str] | None = None) -> list[str]:
    """The `names`, in the order given, that are not one of `among`: the
    enabled brokers, unless a command (setup, health) works on every
    registered one. The non-raising form of `check_brokers`, for a caller
    that collects every error before refusing (batch)."""
    known = registry.enabled_names() if among is None else list(among)
    return [name for name in names if name not in known]


def check_brokers(names, parser, context, among: list[str] | None = None) -> list[str]:
    """`names` unchanged, once each is one of `among` (`invalid_brokers`);
    else the first that is not is refused as INVALID_ARGS."""
    invalid = invalid_brokers(names, among)
    if invalid:
        raise_parser_error(parser, f"Invalid broker specified: {invalid[0]}", context)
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
    before_execute: BeforeExecute | None = None,
    on_executed: Callable[[OrderOutcome], None] | None = None,
) -> Submission:
    """Run `orders` through the submission flow for a CLI command.

    The CLI stops at the first execute-time rejection and fails the command;
    a gate refusal at propose time fails it before anything executes.
    """
    from dataclasses import replace
    from functools import partial
    from execution.engine import ExecutionEngine
    from orders.rsa_reader import ledger_quantities

    engine = brokerage.engine
    if isinstance(engine, ExecutionEngine):
        # Keep --db-path local to this invocation, not the process singleton.
        engine = replace(engine, ledger_lookup=partial(ledger_quantities, store_path))
    try:
        submission = await submit_orders(
            orders,
            engine=engine,
            init_sessions=brokerage.init_sessions,
            store_path=store_path,
            dry_run=is_rehearsal(context),
            emit=messages,
            stop_on_rejection=True,
            before_execute=before_execute,
            on_executed=on_executed,
        )
    except OrderRefused as refused:
        # Chained to the refusal itself, so a caller can see which order.
        raise _refusal_error(refused, len(orders)) from refused

    rejected = submission.rejection
    if rejected is not None:
        execution = rejected.execution
        assert execution is not None  # a rejected outcome has executed
        completed = submission.completed
        raise CliRuntimeError(
            f"Execution rejected by enforcement gate "
            f"({execution.rejection_reason}): {execution.rejection_detail}",
            ExitCode.FULL_BROKER_FAILURE,
            details={
                "reason": execution.rejection_reason,
                "detail": execution.rejection_detail,
                "proposal_id": (rejected.proposal or {}).get("proposal_id"),
                "brokers": rejected.validated,
                "ticker": rejected.order.ticker,
                "qty": rejected.order.quantity,
                "price": rejected.order.price,
                "action": rejected.order.action,
                # Orders that ran before the rejection are not lost from the
                # error output.
                "completed_results": Submission(submission.dry_run, completed).results(),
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
