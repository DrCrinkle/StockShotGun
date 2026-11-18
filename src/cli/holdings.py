"""`holdings`: the positions at every `--broker`, read through the engine."""

from typing import Any

import interaction
from brokers import registry
from brokers.holdings import account_display, position_display
from cli.common import Brokerage, raise_parser_error, brokerage_for
from cli_runtime import CliRuntimeError, ExitCode


def print_holdings(holdings: Any) -> None:
    for account, positions in (holdings or {}).items():
        print(f"\nAccount: {account_display(account)}")
        if not positions:
            print("No positions found")
        for position in positions:
            shown = position_display(position)
            print(
                f"\nSymbol: {shown.symbol}\n"
                f"Quantity: {shown.quantity}\n"
                f"Cost Basis: {shown.cost_basis}\n"
                f"Current Value: {shown.current_value}"
            )


async def run_holdings(
    args, parser, context, brokerage: Brokerage | None = None
) -> tuple[ExitCode, dict[str, Any]]:
    """Every `--broker`'s holdings, read one broker at a time so a login that
    asks the operator something never shares the prompt with another's.

    Any broker that cannot be read fails the command (exit 4): a broker left
    out would read as holding nothing. The ones that were read are kept in
    the error's details."""
    if not args.broker:
        raise_parser_error(parser, "--broker is required for holdings action", context)
    enabled = registry.enabled_names()
    if any(broker not in enabled for broker in args.broker):
        raise_parser_error(parser, "Invalid broker specified for holdings", context)
    brokers = list(dict.fromkeys(args.broker))

    brokerage = brokerage or await brokerage_for(context)
    text = context.output_format != "json"
    holdings: dict[str, Any] = {}
    failures: dict[str, str] = {}
    for broker in brokers:
        try:
            await brokerage.init_sessions([broker])
            holdings[broker] = await brokerage.engine.read_holdings(broker, args.ticker)
        except interaction.InteractionRequired:
            raise
        except Exception as exc:
            failures[broker] = str(exc)
            continue
        if text:
            if len(brokers) > 1:
                print(f"\n=== {broker} ===")
            print_holdings(holdings[broker])

    if failures:
        details: dict[str, Any] = {"broker": next(iter(failures))}
        if len(brokers) > 1:
            details.update(failed_brokers=list(failures), holdings=holdings)
        raise CliRuntimeError(
            "; ".join(f"Failed to fetch holdings for {b}: {e}" for b, e in failures.items()),
            ExitCode.AUTH_SESSION_FAILURE,
            details=details,
        )

    if len(brokers) == 1:
        # The one-broker envelope stays as it always was.
        (broker,) = brokers
        return ExitCode.SUCCESS, {
            "mock": context.mock_brokers,
            "broker": broker,
            "ticker": args.ticker,
            "holdings": holdings[broker],
        }
    return ExitCode.SUCCESS, {
        "mock": context.mock_brokers,
        "brokers": brokers,
        "ticker": args.ticker,
        # broker -> {account_id: [position, ...]}
        "holdings": holdings,
    }
