"""`sweep` command handler — post-reverse-split share detection across brokers.

Two forms, both over `rsa_domain` (the same sweep the router's `run_sweep`
MCP tool runs): `sweep TICKER --ratio N:D --pre-qty N` reads every account at
the chosen brokers; `sweep --from-trade ID` classifies a ledger trade's
positions and records what it saw.
"""

from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from cli_runtime import (
    CliRuntimeError,
    ExitCode,
)
from rsa_domain.ratio import parse_ratio
from rsa_domain.service import (
    InvalidSplitRatio,
    RsaService,
    sweep_ticker,
)
from rsa_domain.sweep import (
    HoldingsReader,
    SweepResult,
    SweepStatus,
    status_summary,
)

from cli.common import (
    Brokerage,
    raise_parser_error,
    brokerage_for,
    check_brokers,
    selected_brokers,
    store_path,
)
from orders.rsa_reader import ledger_reader


def _sweep_result_to_dict(result: SweepResult) -> dict[str, Any]:
    return {
        "broker": result.broker,
        "account_id": result.account_id,
        "holdings_outcome": result.holdings_outcome.value,
        "status": result.status.value,
        "observed_qty": result.observed_qty,
        "expected_post_qty": result.expected_post_qty,
        "pre_split_qty": result.pre_split_qty,
        "profile": asdict(result.profile),
        "details": result.details,
    }


def _format_qty(quantity: float | None) -> str:
    if quantity is None:
        return "---"
    if quantity.is_integer():
        return str(int(quantity))
    return f"{quantity:g}"


def _print_sweep_results(
    ticker: str,
    ratio: str,
    pre_split_qty: int | None,
    results: list[SweepResult],
    force: bool,
) -> None:
    pre = "per position" if pre_split_qty is None else str(pre_split_qty)
    print(f"\nSweep results for {ticker.upper()} (ratio {ratio}, pre-split qty: {pre}):\n")
    for result in results:
        status = result.status.name
        if result.status == SweepStatus.AMBIGUOUS and force:
            detail = "ambiguous; included by --force"
        else:
            detail = result.details.splitlines()[0] if result.details else ""
        print(
            f"  {result.broker:<12} [{result.account_id:<16}] "
            f"{status:<20} qty={_format_qty(result.observed_qty):<6} {detail}"
        )

    summary = status_summary(results)
    print(
        "\nSummary: "
        f"{summary['share_arrived']} arrived, "
        f"{summary['processing']} processing, "
        f"{summary['fractional_pending']} fractional, "
        f"{summary['awaiting_split']} awaiting split, "
        f"{summary['ambiguous']} ambiguous, "
        f"{summary['skipped']} skipped, "
        f"{summary['error']} error"
    )


async def _holdings_reader(
    brokers: list[str], context, brokerage: Brokerage | None
) -> HoldingsReader:
    """The brokerage's holdings reader once the brokers' sessions are up.
    Built only once the arguments are checked, so a bad one never resolves
    a broker module."""
    brokerage = brokerage or await brokerage_for(context)
    await brokerage.init_sessions(brokers)
    return ledger_reader(brokerage.engine)


async def _sweep_trade(args, parser, context, brokerage: Brokerage | None) -> dict[str, Any]:
    """`--from-trade`: the ledger trade's positions, recorded unless mocked."""
    rsa = RsaService(store_path(args))
    trade = rsa.trade(args.from_trade)
    if trade is None:
        raise CliRuntimeError(f"Trade {args.from_trade} not found", ExitCode.INVALID_ARGS)
    if not trade.positions:
        raise CliRuntimeError(
            f"Trade {args.from_trade} has no positions", ExitCode.INVALID_ARGS
        )
    # Only names the operator typed are checked. The ledger's own names go to
    # the reader as they are, so a position at a broker the registry no
    # longer enables is reported on its own (`broker_not_registered`) while
    # the rest sweep, as the router's `run_sweep` does.
    brokers = (
        check_brokers(args.broker, parser, context)
        if args.broker
        else sorted({p.broker for p in trade.positions})
    )
    try:
        sweep = await rsa.sweep_trade(
            trade.id,
            await _holdings_reader(brokers, context, brokerage),
            today=date.today(),
            now=datetime.now(),
            # A mock read is not an observation; never record it.
            persist=not context.mock_brokers,
            brokers=brokers,
        )
    except InvalidSplitRatio as exc:
        raise CliRuntimeError(
            f"Trade {trade.id} has an unreadable split ratio: {exc}", ExitCode.INVALID_ARGS
        ) from exc
    pre_qtys = {p.pre_split_qty for p in trade.positions}
    return {
        "ticker": trade.ticker,
        "ratio": trade.split_ratio,
        # One number when every position bought the same; else see each result.
        "pre_split_qty": next(iter(pre_qtys)) if len(pre_qtys) == 1 else None,
        "selected_brokers": brokers,
        "results": sweep.results,
    }


async def _sweep_ticker(args, parser, context, brokerage: Brokerage | None) -> dict[str, Any]:
    """`TICKER --ratio N:D`: every account at the chosen brokers."""
    try:
        ratio = parse_ratio(args.ratio)
    except ValueError as exc:
        raise_parser_error(parser, str(exc), context)
    if args.pre_qty < 0:
        raise_parser_error(parser, "--pre-qty cannot be negative", context)

    brokers = selected_brokers(args.broker, parser, context)
    ticker = args.ticker.upper()
    return {
        "ticker": ticker,
        "ratio": args.ratio,
        "pre_split_qty": args.pre_qty,
        "selected_brokers": brokers,
        "results": await sweep_ticker(
            ticker, ratio, args.pre_qty, brokers, await _holdings_reader(brokers, context, brokerage)
        ),
    }


async def run_sweep(args, parser, context, brokerage: Brokerage | None = None):
    if args.from_trade is not None:
        if args.ticker is not None or args.ratio is not None:
            raise_parser_error(
                parser,
                "--from-trade cannot be combined with positional ticker or --ratio",
                context,
            )
        swept = await _sweep_trade(args, parser, context, brokerage)
    elif args.ticker is None or args.ratio is None:
        raise_parser_error(
            parser,
            "sweep requires either --from-trade or both ticker and --ratio",
            context,
        )
    else:
        swept = await _sweep_ticker(args, parser, context, brokerage)

    results: list[SweepResult] = swept["results"]
    if context.output_format != "json":
        _print_sweep_results(
            swept["ticker"], swept["ratio"], swept["pre_split_qty"], results, args.force
        )

    sellable_statuses = {SweepStatus.SHARE_ARRIVED}
    if args.force:
        sellable_statuses.add(SweepStatus.AMBIGUOUS)
    # Nothing read at all: no broker configured (3), or a read that failed
    # (4, as `holdings` reports a failed read).
    unread = {result.status for result in results}
    exit_code = ExitCode.SUCCESS
    if results and unread <= {SweepStatus.SKIPPED, SweepStatus.ERROR}:
        exit_code = (
            ExitCode.AUTH_SESSION_FAILURE
            if SweepStatus.ERROR in unread
            else ExitCode.CONFIG_CREDENTIAL_MISSING
        )

    return exit_code, {
        "mock": context.mock_brokers,
        "ticker": swept["ticker"],
        "ratio": swept["ratio"],
        "pre_split_qty": swept["pre_split_qty"],
        "force": args.force,
        "trade_id": args.from_trade,
        "selected_brokers": swept["selected_brokers"],
        "results": [_sweep_result_to_dict(result) for result in results],
        "summary": status_summary(results),
        "sellable": [
            _sweep_result_to_dict(result)
            for result in results
            if result.status in sellable_statuses
        ],
    }
