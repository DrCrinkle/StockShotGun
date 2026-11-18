"""`holdings`: one broker's positions, read through the engine."""

from typing import Any

import interaction
from brokers import registry
from brokers.holdings import account_display, position_display
from cli.common import Brokerage, _raise_parser_error, brokerage_for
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
    if not args.broker:
        _raise_parser_error(parser, "--broker is required for holdings action", context)
    broker = args.broker[0]
    if broker not in registry.enabled_names():
        _raise_parser_error(parser, "Invalid broker specified for holdings", context)

    brokerage = brokerage or await brokerage_for(context)
    try:
        await brokerage.init_sessions([broker])
        holdings = await brokerage.engine.read_holdings(broker, args.ticker)
    except interaction.InteractionRequired:
        raise
    except Exception as exc:
        raise CliRuntimeError(
            f"Failed to fetch holdings for {broker}: {exc}",
            ExitCode.AUTH_SESSION_FAILURE,
            details={"broker": broker},
        ) from exc

    if context.output_format != "json":
        print_holdings(holdings)

    return ExitCode.SUCCESS, {
        "mock": context.mock_brokers,
        "broker": broker,
        "ticker": args.ticker,
        "holdings": holdings,
    }
