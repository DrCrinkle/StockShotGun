"""`holdings`: one broker's positions, read through the engine."""

from typing import Any

import interaction
from brokers import registry  # type: ignore[import-untyped]
from cli.common import Brokerage, _raise_parser_error, brokerage_for
from cli_runtime import CliRuntimeError, ExitCode  # type: ignore[import-untyped]


def print_holdings(holdings: Any) -> None:
    for account, positions in (holdings or {}).items():
        # Webull keys accounts `profile:account_id` when it has several logins.
        profile_name, account_id = "", str(account)
        if ":" in account_id:
            profile_name, account_id = account_id.split(":", 1)
        if profile_name:
            print(f"\nAccount: {account_id} (Profile: {profile_name})")
        else:
            print(f"\nAccount: {account_id}")
        if not positions:
            print("No positions found")
        for pos in positions:
            quantity = pos.get("quantity", 0)
            cost_basis = pos.get("cost_basis")
            current_value = pos.get("current_value")
            if current_value is None:
                current_value = pos.get("value")
            if current_value is None and pos.get("price") is not None:
                try:
                    current_value = float(pos["price"]) * float(quantity)
                except (TypeError, ValueError):
                    current_value = None
            print(
                f"\nSymbol: {pos.get('symbol', 'N/A')}\n"
                f"Quantity: {quantity}\n"
                f"Cost Basis: {_dollars(cost_basis)}\n"
                f"Current Value: {_dollars(current_value)}"
            )


def _dollars(value: Any) -> str:
    return "N/A" if value is None else f"${float(value):.2f}"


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
