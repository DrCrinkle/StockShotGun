"""The agent-facing CLI: JSON output and an explicit propose-then-execute.

Orders run through the same submission flow as every other surface
(`orders.submission`): sessions, each broker's pre-flight check, the
enforcement gate at propose, and the RSA ledger for every placed buy. Live
placement is deliberately two steps; a single-call live order is forbidden
(ISC-18).

Subcommands:
  list-brokers                          — per-broker health, MFA, fractional flags
  holdings [TICKER] [--broker B ...]    — fan-out get_holdings across selected brokers
  propose SIDE QTY TICKER [--brokers ...] [--price P] [--dry-run/--live]
                                        — pre-flight, then mint a proposal; prints
                                          proposal_id + estimate. Nothing fires
                                          until a follow-up `execute`.
  execute PROPOSAL_ID [--live] [--split-ratio N:D]
                                        — execute a previously minted proposal;
                                          dry-run by default — must pass --live
                                          to place real orders. A placed buy is
                                          written to the RSA ledger under
                                          --split-ratio, else a staged signal's.
  dry-run SIDE QTY TICKER [--brokers ...] [--price P]
                                        — propose + dry-execute in one call. Never
                                          fires live.
  audit-verify                          — walk the tamper-evident audit log
  sync-fills                            — reconcile tracked orders without placement

Live order placement requires the two-step flow:
  $ python -m agentic.cli propose buy 10 TSLA --brokers TastyTrade --price 5.0 --live
  Proposed: <proposal_id>  estimated_usd=100.00  expires=...
  $ python -m agentic.cli execute <proposal_id> --live

Exit codes follow `cli_runtime.ExitCode`, as the operator CLI's do: 0 every
leg placed, 5 some legs failed, 6 every leg failed or the execution was
rejected, 3 pre-flight left no broker to propose to, 2 the gate refused the
order, 10 an unexpected error (its traceback on stderr). `audit-verify` exits
1 when the chain is broken.

All commands honor `--json`; with it stdout carries only the JSON payload,
and progress lines go in its `messages`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import traceback
from collections.abc import Awaitable, Callable
from typing import Any

import settings
from cli_runtime import ExitCode, compute_trade_exit_code
from enforcement import GateError
from execution.engine import AccountTargetError, ExecutionEngine, NoBrokerDiscovered
from execution.ports import ExecutionResult
from orders.shared_engine import init_live_sessions, live_engine, shutdown_sessions
from orders.submission import (
    Order,
    OrderOutcome,
    OrderRefused,
    execute_stored_proposal,
    propose_orders,
    render_execution_result,
    submit_orders,
)

AUDIT_CHAIN_BROKEN = 1

Result = tuple[int, Any]


class _Progress:
    """Progress lines: printed as they come in text mode, collected for the
    payload's `messages` in JSON mode."""

    def __init__(self, as_json: bool) -> None:
        self._json = as_json
        self.lines: list[str] = []

    def __call__(self, message: str) -> None:
        if self._json:
            self.lines.append(message)
        else:
            print(message)

    def attach(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {**payload, "messages": self.lines} if self._json else payload


def _print(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
        return
    for k, v in payload.items():
        print(f"  {k}: {v}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentic.cli",
        description="Gated multi-broker CLI — every order routes through the enforcement core",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable JSON output")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-brokers", help="show per-broker health + capability flags")
    sub.add_parser("audit-verify", help="walk the audit log hash chain; report integrity")
    sub.add_parser('sync-fills', help='read pending broker orders and append confirmed fills, never place orders')
    for command in ('reset-halt', 'reset-loop'):
        reset = sub.add_parser(command, help='operator review in an interactive terminal only')
        reset.add_argument('--reason', required=True)
        if command == 'reset-loop':
            reset.add_argument('trade_id', type=int)
    fill = sub.add_parser('record-fill', help='record a confirmed broker fill, never an order acceptance')
    fill.add_argument('execution_key')
    fill.add_argument('fill_id')
    for field in ('price', 'quantity', 'quote', 'session-start-equity', 'equity'):
        fill.add_argument('--' + field, type=float, required=True)

    p_h = sub.add_parser("holdings", help="fan-out get_holdings across brokers")
    p_h.add_argument("ticker", nargs="?", default=None, help="optional ticker filter")
    p_h.add_argument(
        "--broker",
        dest="brokers",
        action="append",
        help="broker name; repeat for multiple; omit for all",
    )

    p_p = sub.add_parser("propose", help="mint a fan-out proposal (does not fire)")
    p_p.add_argument("side", choices=["buy", "sell"])
    p_p.add_argument("qty", type=float)
    p_p.add_argument("ticker")
    p_p.add_argument("--brokers", default=None, help="comma-separated broker names; omit for all")
    p_p.add_argument("--price", type=float, default=None)
    grp = p_p.add_mutually_exclusive_group()
    grp.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    grp.add_argument("--live", dest="dry_run", action="store_false")

    p_e = sub.add_parser("execute", help="execute a previously minted proposal")
    p_e.add_argument("proposal_id")
    p_e.add_argument("--live", dest="dry_run", action="store_false", default=True)
    p_e.add_argument(
        "--split-ratio",
        default=None,
        help="reverse-split ratio a placed buy is recorded under in the RSA ledger "
        "(e.g. 1:100); omit to use a staged signal's",
    )

    p_d = sub.add_parser(
        "dry-run", help="convenience: propose + dry-execute (never fires live)"
    )
    p_d.add_argument("side", choices=["buy", "sell"])
    p_d.add_argument("qty", type=float)
    p_d.add_argument("ticker")
    p_d.add_argument("--brokers", default=None)
    p_d.add_argument("--price", type=float, default=None)

    return parser


def _parse_broker_list(raw: str | None) -> list[str] | None:
    """The brokers `--brokers` names, or None when it was not given. A list that
    names none (an unset shell variable) is refused, never read as "all"."""
    if raw is None:
        return None
    names = [b.strip() for b in raw.split(",") if b.strip()]
    if not names:
        raise GateError("--brokers names no broker; omit it to use every enabled broker")
    return names


def _order(engine: ExecutionEngine, args: argparse.Namespace) -> Order:
    brokers = _parse_broker_list(args.brokers) or list(engine.broker_servers)
    return Order(
        action=args.side,
        quantity=args.qty,
        ticker=args.ticker,
        price=args.price,
        brokers=tuple(brokers),
    )


def _execution_exit_code(execution: ExecutionResult) -> int:
    if execution.is_rejected:
        return int(ExitCode.FULL_BROKER_FAILURE)
    return int(compute_trade_exit_code(render_execution_result(execution)))


async def _cmd_list_brokers(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    return int(ExitCode.SUCCESS), await engine.list_brokers()


async def _cmd_holdings(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    return int(ExitCode.SUCCESS), await engine.get_holdings(ticker=args.ticker, brokers=args.brokers)


async def _cmd_propose(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    progress = _Progress(args.json)
    (outcome,) = await propose_orders(
        [_order(engine, args)],
        engine=engine,
        init_sessions=init_live_sessions,
        dry_run=args.dry_run,
        emit=progress,
    )
    if outcome.proposal is None:
        return int(ExitCode.CONFIG_CREDENTIAL_MISSING), progress.attach(_nothing_proposed(outcome))
    return int(ExitCode.SUCCESS), progress.attach(
        {**outcome.proposal, "validation_skipped": [s.as_dict() for s in outcome.validation_skipped]}
    )


def _nothing_proposed(outcome: OrderOutcome) -> dict[str, Any]:
    """Why an order was dropped before it was proposed: every broker failed
    pre-flight or sat out account discovery. `propose` and `dry-run` both
    report it this way."""
    undiscovered = [s.as_dict() for s in outcome.discovery_skipped]
    return {
        "ok": False,
        "reason": NoBrokerDiscovered.reason if undiscovered else "preflight_failed",
        "error": "every broker failed pre-flight or account discovery; nothing was proposed",
        "validation_skipped": [s.as_dict() for s in outcome.validation_skipped],
        "discovery_skipped": undiscovered,
    }


async def _cmd_execute(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    progress = _Progress(args.json)
    executed = await execute_stored_proposal(
        args.proposal_id,
        engine=engine,
        store_path=settings.store_path(),
        dry_run=args.dry_run,
        emit=progress,
        split_ratio=args.split_ratio,
    )
    return _execution_exit_code(executed), progress.attach(executed.as_dict())


async def _cmd_dry_run(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    progress = _Progress(args.json)
    submission = await submit_orders(
        [_order(engine, args)],
        engine=engine,
        init_sessions=init_live_sessions,
        store_path=settings.store_path(),
        dry_run=True,
        emit=progress,
        stop_on_rejection=True,
    )
    (outcome,) = submission.outcomes
    if outcome.execution is None:
        return int(ExitCode.CONFIG_CREDENTIAL_MISSING), progress.attach(
            {"proposal": None, "execution": None, **_nothing_proposed(outcome)}
        )
    return _execution_exit_code(outcome.execution), progress.attach(
        {
            "proposal": outcome.proposal,
            "execution": outcome.execution.as_dict(),
            "validation_skipped": [s.as_dict() for s in outcome.validation_skipped],
        }
    )


async def _cmd_sync_fills(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    return 0, await engine.sync_fills()


async def _cmd_audit_verify(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    ok, lines, msg = engine.core.audit.verify()
    payload = {
        "ok": ok,
        "lines_checked": lines,
        "first_break": msg,
        "path": str(engine.core.audit.path),
    }
    return (int(ExitCode.SUCCESS) if ok else AUDIT_CHAIN_BROKEN), payload


async def _operator_action(engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    if not sys.stdin.isatty() or args.json:
        raise GateError('Requires an interactive operator terminal')
    if args.cmd == 'record-fill':
        if input('Type FILL to record this confirmed broker execution: ') != 'FILL':
            raise GateError('No fill recorded')
        written = engine.core.record_fill(
            execution_key=args.execution_key, fill_id=args.fill_id, price=args.price,
            quantity=args.quantity, quote=args.quote,
            session_start_equity=args.session_start_equity, equity=args.equity,
        )
        return 0, {'recorded': written, 'duplicate': not written}
    if not args.reason.strip() or input(f'Type RESET to confirm {args.cmd}: ') != 'RESET':
        raise GateError('Reset not confirmed')
    if args.cmd == 'reset-loop':
        from rsa_domain.service import RsaService
        RsaService(settings.store_path()).reset_loop(args.trade_id, args.reason)
    else:
        engine.core.reset_halt(args.reason)
    return 0, {'reset': args.cmd}


HANDLERS: dict[str, Callable[[ExecutionEngine, argparse.Namespace], Awaitable[Result]]] = {
    'reset-halt': _operator_action,
    'reset-loop': _operator_action,
    'record-fill': _operator_action,
    'sync-fills': _cmd_sync_fills,
    "list-brokers": _cmd_list_brokers,
    "holdings": _cmd_holdings,
    "propose": _cmd_propose,
    "execute": _cmd_execute,
    "dry-run": _cmd_dry_run,
    "audit-verify": _cmd_audit_verify,
}


async def _run_and_shutdown(handler, engine: ExecutionEngine, args: argparse.Namespace) -> Result:
    try:
        return await handler(engine, args)
    finally:
        await shutdown_sessions()


def run(argv: list[str] | None = None, *, engine: ExecutionEngine | None = None) -> int:
    """Entrypoint. `engine` is the engine to run against; `python -m
    agentic.cli` builds one over every enabled broker with the real audit log.

    A gate refusal is an answer (exit 2, `reason` names the gate); anything
    else that raises is an error (exit 10, traceback on stderr), never
    reported as a refusal.
    """
    args = build_parser().parse_args(argv)
    handler = HANDLERS[args.cmd]
    # With --json, stdout carries only the payload: broker SDKs and session
    # setup print to stdout, so that output goes to stderr while it runs.
    quiet = contextlib.redirect_stdout(sys.stderr) if args.json else contextlib.nullcontext()
    try:
        with quiet:
            code, payload = asyncio.run(
                _run_and_shutdown(
                    handler, engine or live_engine(), args
                )
            )
    except OrderRefused as refused:
        code, payload = _refusal(refused.cause)
    except (GateError, AccountTargetError) as refused:
        code, payload = _refusal(refused)
    except Exception as exc:  # noqa: BLE001 — reported as an error, never as a refusal
        traceback.print_exc(file=sys.stderr)
        code = int(ExitCode.INTERNAL_ERROR)
        payload = {"ok": False, "reason": "internal_error", "error": f"{type(exc).__name__}: {exc}"}
    _print(payload, args.json)
    return code


def _refusal(cause: GateError | AccountTargetError) -> Result:
    reason = cause.reason if isinstance(cause, GateError) else "invalid_account_target"
    return int(ExitCode.INVALID_ARGS), {"ok": False, "error": str(cause), "reason": reason}


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
