import argparse
import asyncio
import contextlib
import json
import sys
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import interaction
from enforcement import GateError
from brokers import session_manager

from cli_runtime import (
    CliRuntimeError,
    ExecutionContext,
    ExitCode,
    build_response_envelope,
)

from cli.common import _raise_parser_error
from cli.automate import _run_automate_from_recap
from cli.credentials import run_fidelity_login, run_setup, run_webull_token
from cli.health import run_health
from cli.signals import _run_signals
from cli.status import _run_status
from cli.sweep import _run_sweep
from cli.batch import _run_batch_from_file
from cli.holdings import run_holdings
from cli.trade import run_trade

warnings.filterwarnings(
    "ignore",
    message="urllib3.*or chardet.*doesn't match a supported version",
    category=UserWarning,
)

def _json_requested_from_argv(argv):
    return _extract_option_value(argv, "--output").lower() == "json"


def _extract_option_value(argv, option_name):
    if option_name not in argv:
        return ""
    idx = argv.index(option_name)
    if idx + 1 < len(argv):
        return argv[idx + 1]
    return ""


def _extract_action_from_argv(argv):
    return next((token for token in argv if token in COMMANDS), None)


class RuntimeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        if _json_requested_from_argv(sys.argv[1:]):
            request_id = _extract_option_value(sys.argv[1:], "--request-id")
            if not request_id:
                request_id = ExecutionContext(command=None).request_id
            response = build_response_envelope(
                ok=False,
                command=_extract_action_from_argv(sys.argv[1:]),
                request_id=request_id,
                errors=[
                    {
                        "message": f"{self.prog}: error: {message}",
                        "exit_code": int(ExitCode.INVALID_ARGS),
                        "details": {},
                    }
                ],
            )
            print(json.dumps(response))
            raise SystemExit(int(ExitCode.INVALID_ARGS))

        super().error(message)


def _emit_runtime_error(error, context):
    if context.output_format == "json":
        response = build_response_envelope(
            ok=False,
            command=context.command,
            request_id=context.request_id,
            errors=[
                {
                    "message": error.message,
                    "exit_code": int(error.exit_code),
                    "details": error.details or {},
                }
            ],
        )
        print(json.dumps(response))
        return

    print(str(error), file=sys.stderr)


def _emit_runtime_success(context, data):
    if context.output_format != "json":
        return

    response = build_response_envelope(
        ok=True,
        command=context.command,
        request_id=context.request_id,
        data=data,
    )
    print(json.dumps(response))


def _emit_log_event(context, level, event, details=None):
    if context.log_format != "jsonl":
        return

    log_record = {
        "request_id": context.request_id,
        "command": context.command,
        "level": level,
        "event": event,
        "details": details or {},
    }
    serialized = json.dumps(log_record)

    if context.log_file:
        with open(context.log_file, "a", encoding="utf-8") as log_handle:
            log_handle.write(serialized + "\n")
    else:
        print(serialized, file=sys.stderr)


Handler = Callable[[Any, Any, Any], Awaitable[tuple[ExitCode, dict[str, Any]]]]


# A flag both the root parser and a subcommand declare: `--db-path` and
# `--split-ratio` must also parse before any subcommand, for the batch path
# (`--from-file` takes none). A subcommand's copy defaults to SUPPRESS, since
# a subparser default would overwrite the value the root already parsed.
def _db_path_arg(parser: argparse.ArgumentParser, default: Any = argparse.SUPPRESS) -> None:
    parser.add_argument(
        "--db-path",
        default=default,
        help="SQLite path for automation state and dedupe (default: SSG_DB_PATH, else logs/automation.sqlite3 under the project root)",
    )


def _split_ratio_arg(parser: argparse.ArgumentParser, default: Any = argparse.SUPPRESS) -> None:
    parser.add_argument(
        "--split-ratio",
        default=default,
        help=(
            "Reverse-split ratio for RSA ledger capture on a buy (e.g. 1:100). "
            "Omit to resolve it from a pending buy signal for the ticker."
        ),
    )


def _trade_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("quantity", type=int, help="Quantity to trade")
    parser.add_argument("ticker", help="Ticker symbol")
    parser.add_argument("price", nargs="?", type=float, help="Price for limit order (optional)")
    _db_path_arg(parser)
    _split_ratio_arg(parser)


def _automate_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--recap-file",
        default="",
        help="Path to chat recap text file for automate action",
    )
    parser.add_argument(
        "--default-qty",
        type=int,
        default=1,
        help="Default quantity used for generated buy/sell orders",
    )
    parser.add_argument(
        "--today-mmdd",
        default="",
        help="Override current date in MM/DD for automation evaluation",
    )
    _db_path_arg(parser)


def _holdings_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("ticker", nargs="?", help="Ticker symbol")


def _sweep_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "ticker",
        nargs="?",
        default=None,
        help="Ticker symbol to sweep (required unless --from-trade is used)",
    )
    parser.add_argument(
        "--ratio",
        default=None,
        help="Reverse split ratio in N:D format, for example 1:25 (required unless --from-trade)",
    )
    parser.add_argument(
        "--pre-qty", type=int, default=1, help="Pre-split shares purchased per broker/account"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Include ambiguous positions in the sellable result set",
    )
    parser.add_argument(
        "--from-trade",
        type=int,
        default=None,
        help="Load ticker, ratio, expected_split_date, and per-broker positions from rsa_trades by id",
    )
    _db_path_arg(parser)


def _signals_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "signals_action",
        choices=["scan", "list"],
        help="scan: poll the calendar and persist; list: read staged signals",
    )
    parser.add_argument(
        "--status",
        default=None,
        choices=["new", "promoted", "dismissed", "expired"],
        help="Filter listed signals by status (new, promoted, dismissed, expired)",
    )
    _db_path_arg(parser)


def _no_args(parser: argparse.ArgumentParser) -> None:
    return None


def _status_args(parser: argparse.ArgumentParser) -> None:
    _db_path_arg(parser)


@dataclass(frozen=True)
class Command:
    """One subcommand: its parser, its handler, and the policies dispatch
    applies to it. The parser, `run_cli`, the `--account` guard, the
    `--from-file` check and the `--non-interactive` refusal all read this."""

    name: str
    help: str
    run: Handler
    add_args: Callable[[argparse.ArgumentParser], None] = _no_args
    description: str | None = None
    honors_account: bool = False  # reads `--account`
    accepts_from_file: bool = False  # may be combined with `--from-file` (batch)
    # Why the command needs a human; set means `--non-interactive` refuses it.
    interactive_only: str | None = None


COMMANDS: dict[str, Command] = {
    c.name: c
    for c in (
        *(
            Command(
                action,
                f"{action.capitalize()} across selected brokers",
                run_trade,
                _trade_args,
                honors_account=True,
                accepts_from_file=True,
            )
            for action in ("buy", "sell")
        ),
        Command(
            "setup",
            "Configure broker credentials",
            run_setup,
            interactive_only="interactive input",
        ),
        Command(
            "webull-token",
            "Create and verify the Webull OpenAPI trade token",
            run_webull_token,
            interactive_only="interactive verification in the Webull app",
        ),
        Command(
            "fidelity-login",
            "Interactively sign in to Fidelity and save the browser session",
            run_fidelity_login,
            description=(
                "One-time interactive Fidelity login. Opens a real (headed) browser so "
                "you can enter your username, password, and MFA challenge by hand, then "
                "saves the resulting cookie jar. Every later Fidelity call reuses that "
                "saved session headlessly; re-run this command when the session expires. "
                "Needs a graphical session -- on a headless shell, export DISPLAY and "
                "XAUTHORITY for the logged-in desktop session before running it."
            ),
            interactive_only="interactive sign-in in a headed browser",
        ),
        Command("holdings", "Fetch holdings for one broker", run_holdings, _holdings_args),
        Command("health", "Check broker configuration health", run_health),
        Command(
            "automate",
            "Run automation from recap state",
            _run_automate_from_recap,
            _automate_args,
        ),
        Command(
            "sweep", "Detect post-reverse-split shares across brokers", _run_sweep, _sweep_args
        ),
        Command(
            "signals",
            "Scan/list reverse-split signals from the Nasdaq calendar",
            _run_signals,
            _signals_args,
        ),
        Command(
            "status",
            "Aggregate JSON snapshot of RSA state (for Pulse/monitoring)",
            _run_status,
            _status_args,
        ),
    )
}


def _reject_unhonored_account(args) -> None:
    """Refuse `--account` on any path that does not honor it.

    Only the commands that honor it declare `--account`, so argparse rejects
    it after any other subcommand. This catches what argparse cannot see:
    `--from-file` batch (which outranks even a `buy` action in `run_cli`'s
    dispatch, so `buy --from-file` is batch, not a trade), the interactive
    TUI, and an `--account` typed BEFORE the subcommand. `main` calls it
    before choosing between the TUI and `run_cli`, so every entry point
    passes through it.
    """
    if not getattr(args, "account", None):
        return
    command = COMMANDS.get(args.action)
    if command is not None and command.honors_account and not args.from_file:
        return
    where = "batch (--from-file)" if args.from_file else (args.action or "the interactive TUI")
    honored = " and ".join(c.name for c in COMMANDS.values() if c.honors_account)
    raise CliRuntimeError(
        f"--account is not supported by {where}; it is honored only by {honored}. "
        "Re-run without it, or place the scoped order with "
        "`./stockshotgun buy|sell ... --account Broker:account_id`.",
        ExitCode.INVALID_ARGS,
        details={"action": args.action, "account": args.account},
    )


async def run_cli(args, parser, context) -> tuple[ExitCode, dict[str, Any]]:
    command = COMMANDS.get(args.action)
    if args.from_file:
        if command is not None and not command.accepts_from_file:
            _raise_parser_error(
                parser,
                f"--from-file runs a batch of buy/sell orders; it cannot be combined with {args.action}",
                context,
            )
        return await _run_batch_from_file(args, parser, context)
    if command is None:
        raise CliRuntimeError("An action is required", ExitCode.INVALID_ARGS)
    if command.interactive_only and context.non_interactive:
        raise CliRuntimeError(
            f"{command.name} requires {command.interactive_only}; "
            "rerun without --non-interactive",
            ExitCode.NON_INTERACTIVE_INPUT_REQUIRED,
        )
    return await command.run(args, parser, context)


def _add_shared_cli_args(parser, suppress_defaults: bool = False):
    """The flags every command takes, on the root parser and (with SUPPRESS
    defaults, so they never overwrite a root value) on every subcommand. A
    flag only some commands read is declared by those commands alone."""
    default = argparse.SUPPRESS if suppress_defaults else None
    text_default = argparse.SUPPRESS if suppress_defaults else "text"
    false_default = argparse.SUPPRESS if suppress_defaults else False
    empty_default = argparse.SUPPRESS if suppress_defaults else ""

    parser.add_argument(
        "--broker",
        action="append",
        default=default,
        help="Broker(s) to use. Can be specified multiple times (e.g., --broker Public --broker Robinhood)",
    )
    parser.add_argument(
        "--output",
        choices=["text", "json"],
        default=text_default,
        help="Output format (reserved for agent-safe machine output)",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        default=false_default,
        help="Disable interactive input prompts (reserved for agent mode)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=false_default,
        help="Validate execution without placing orders (reserved for agent mode)",
    )
    parser.add_argument(
        "--mock-brokers",
        action="store_true",
        default=false_default,
        help="Use deterministic mock broker responses instead of live broker calls",
    )
    parser.add_argument(
        "--log-format",
        choices=["text", "jsonl"],
        default=text_default,
        help="Log format (reserved for structured agent logging)",
    )
    parser.add_argument(
        "--request-id",
        default=empty_default,
        help="Optional request correlation id",
    )
    parser.add_argument(
        "--log-file",
        default=empty_default,
        help="Optional path for structured logs when --log-format jsonl is used",
    )
    parser.add_argument(
        "--from-file",
        default=empty_default,
        help="Load and execute batch orders from a JSON file",
    )


def _build_parser():
    parser = RuntimeArgumentParser(
        description="A one click solution to submitting an order across multiple brokers"
    )
    _add_shared_cli_args(parser)
    # The batch path (`--from-file`) has no subcommand to declare these.
    _db_path_arg(parser, default=None)
    _split_ratio_arg(parser, default="")
    # Declared at the ROOT only so the batch path (`--from-file`, which takes
    # no subcommand) and a pre-subcommand `--account` parse cleanly enough to
    # be REFUSED BY NAME at dispatch — see `_reject_unhonored_account`.
    # Without it argparse swallows the value as the `action` positional and
    # reports an invalid-choice error that never mentions --account.
    parser.add_argument(
        "--account",
        action="append",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.set_defaults(quantity=None, ticker=None, price=None, force=False)

    shared_parent = argparse.ArgumentParser(add_help=False)
    _add_shared_cli_args(shared_parent, suppress_defaults=True)

    subparsers = parser.add_subparsers(dest="action", metavar="action")
    for command in COMMANDS.values():
        sub = subparsers.add_parser(
            command.name,
            parents=[shared_parent],
            help=command.help,
            description=command.description,
        )
        command.add_args(sub)
        if command.honors_account:
            # Only on the commands that read it, never on the shared parent:
            # every other subcommand rejects it as an unrecognized argument.
            sub.add_argument(
                "--account",
                action="append",
                # SUPPRESS, not None: a subparser default OVERWRITES the value
                # the root parser already parsed, so a plain default would
                # silently discard `./stockshotgun --account F:X buy 1 KAPA`.
                default=argparse.SUPPRESS,
                help=(
                    "Account(s) to target, qualified by broker (e.g. --account "
                    "SoFi:ACCT1001). Repeatable. Implies --broker for the brokers "
                    "named. Omit to use every account at every selected broker."
                ),
            )
    return parser


async def _run_cli_and_shutdown(args, parser, context):
    """Run the CLI command and shut sessions down inside the SAME event loop.

    The shared httpx client (``brokers.base.http_client``) binds its
    connection pool to the event loop that first uses it. Closing it from a
    second ``asyncio.run()`` (a different loop) is fragile and can raise
    "Event loop is closed", leaking connections. Running the command and the
    shutdown in one loop keeps the client's lifecycle on a single loop.
    """
    try:
        return await run_cli(args, parser, context)
    finally:
        await session_manager.shutdown()


def _shutdown_sessions_best_effort():
    """Close sessions for paths that don't own a long-lived loop (TUI)."""
    try:
        asyncio.run(session_manager.shutdown())
    except Exception:
        session_manager.cleanup()


def main():
    parser = _build_parser()
    args = parser.parse_args()

    context = ExecutionContext(
        command=(args.action or ("batch" if args.from_file else None)),
        output_format=args.output,
        non_interactive=args.non_interactive,
        dry_run=args.dry_run,
        mock_brokers=args.mock_brokers,
        log_format=args.log_format,
        log_file=args.log_file,
        request_id=args.request_id,
    )

    try:
        _emit_log_event(
            context,
            "info",
            "command_start",
            {
                "action": args.action,
                "from_file": args.from_file,
                "dry_run": args.dry_run,
                "mock_brokers": args.mock_brokers,
                "non_interactive": args.non_interactive,
            },
        )

        if context.non_interactive:
            interaction.set_unattended(True)

        # Before the TUI branch: the TUI has no account selector either, and
        # `run_cli` is never reached on that path.
        _reject_unhonored_account(args)

        if not any([args.action, args.quantity, args.ticker, args.from_file]):
            # The TUI always places live orders at live brokers: a rehearsal
            # flag there would be accepted and dropped, on a real-money path.
            rehearsal = [
                flag
                for flag, on in (("--dry-run", args.dry_run), ("--mock-brokers", args.mock_brokers))
                if on
            ]
            if rehearsal:
                raise CliRuntimeError(
                    f"{' and '.join(rehearsal)} not supported by the interactive TUI, "
                    "which places live orders. Run buy, sell or --from-file with it.",
                    ExitCode.INVALID_ARGS,
                )
            if context.non_interactive:
                raise CliRuntimeError(
                    "Action is required in --non-interactive mode",
                    ExitCode.INVALID_ARGS,
                )
            if context.output_format == "json":
                raise CliRuntimeError(
                    "Action is required when using --output json",
                    ExitCode.INVALID_ARGS,
                )
            # Imported here: the TUI pulls in urwid and the Robinhood SDK,
            # which no CLI command needs.
            from tui.app import run_tui

            try:
                run_tui()
            finally:
                _shutdown_sessions_best_effort()
            return int(ExitCode.SUCCESS)
        else:
            # In JSON mode, stdout must carry only the JSON envelope emitted
            # below. Broker progress messages and third-party broker SDKs
            # print to stdout, so route all of that to stderr while the
            # command runs; humans still see it, machines get clean JSON.
            stdout_guard = (
                contextlib.redirect_stdout(sys.stderr)
                if context.output_format == "json"
                else contextlib.nullcontext()
            )
            with stdout_guard:
                exit_code, data = asyncio.run(
                    _run_cli_and_shutdown(args, parser, context)
                )
            _emit_runtime_success(context, data)
            _emit_log_event(
                context,
                "info",
                "command_success",
                {"exit_code": int(exit_code)},
            )
            return int(exit_code)
    except (CliRuntimeError, interaction.InteractionRequired, GateError) as raised:
        if isinstance(raised, interaction.InteractionRequired):
            err = CliRuntimeError(
                "Interactive input required but --non-interactive mode is enabled",
                ExitCode.NON_INTERACTIVE_INPUT_REQUIRED,
                details={"prompt": raised.prompt},
            )
        elif isinstance(raised, GateError):
            err = CliRuntimeError(raised.message, ExitCode.INVALID_ARGS)
        else:
            err = raised
        _emit_runtime_error(err, context)
        _emit_log_event(
            context,
            "error",
            "command_error",
            {"exit_code": int(err.exit_code), "message": err.message},
        )
        return int(err.exit_code)
    except Exception as exc:
        error = CliRuntimeError(
            f"Unexpected internal error: {exc}",
            ExitCode.INTERNAL_ERROR,
        )
        _emit_runtime_error(error, context)
        _emit_log_event(
            context,
            "error",
            "command_error",
            {"exit_code": int(error.exit_code), "message": error.message},
        )
        return int(error.exit_code)
    finally:
        if context.non_interactive:
            interaction.set_unattended(False)
        # The async shutdown runs inside the command's own loop (see
        # _run_cli_and_shutdown); this is the loop-free, idempotent net for
        # early-exit paths.
        session_manager.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
