"""`buy` / `sell`: one order across the selected brokers, through the shared
submission flow (`cli.submission`), rendered as the trade envelope."""

from typing import Any

from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
    compute_trade_exit_code,
)
from brokers import registry  # type: ignore[import-untyped]
from brokers.registry import broker_functions_map  # type: ignore[import-untyped]
from cli.account_selector import AccountSelectorError, parse_account_selectors

# Per-broker trade/holdings/validate functions, derived from the broker
# registry (single source of truth; ADR 0004).
BROKER_FUNCTIONS = broker_functions_map()

from cli.common import (
    Brokerage,
    MessageSink,
    _mock_batch_results,
    _raise_parser_error,
    live_brokerage,
    print_summary,
    store_path,
    submit,
)
from cli.submission import Order, tally


async def run_trade(
    args, parser, context, brokerage: Brokerage | None = None
) -> tuple[ExitCode, dict[str, Any]]:
    if not all([args.quantity, args.ticker]):
        _raise_parser_error(
            parser, "Quantity and ticker are required for buy/sell actions", context
        )
    ticker = args.ticker.strip().upper()

    # Parse the account selection FIRST: it decides the broker set when
    # `--broker` is absent, and a malformed selector must not survive as far
    # as a minted token.
    try:
        account_selection = parse_account_selectors(getattr(args, "account", None))
    except AccountSelectorError as exc:
        raise CliRuntimeError(str(exc), ExitCode.INVALID_ARGS) from exc

    # Determine which brokers to use
    if args.broker:
        # Use only the specified broker(s)
        brokers_to_use = args.broker
        # Validate that all specified brokers are available
        for broker_name in brokers_to_use:
            if broker_name not in BROKER_FUNCTIONS:
                _raise_parser_error(
                    parser, f"Invalid broker specified: {broker_name}", context
                )
        # Both flags given: the two must agree. Silently taking the union
        # would widen the order past what the operator asked for (a token
        # minted for brokers they did not name); silently dropping the
        # selector would narrow it. Neither is ours to decide — say so
        # (final review R23).
        outside = sorted(b for b in account_selection if b not in brokers_to_use)
        if outside:
            raise CliRuntimeError(
                f"--account names {', '.join(outside)}, which --broker does not "
                f"select ({', '.join(brokers_to_use)}). Add them to --broker, or "
                "drop --broker and let --account choose the brokers.",
                ExitCode.INVALID_ARGS,
            )
    elif account_selection:
        # `--account` implies `--broker` (spec: specs/account-scoped-brokers.md,
        # "one account, broker implied"). Without this the selector narrowed one
        # broker to one account and left every OTHER broker at full fan-out —
        # so `--account Fennel:X` minted a token for the whole estate.
        brokers_to_use = list(account_selection)
        for broker_name in brokers_to_use:
            if broker_name not in BROKER_FUNCTIONS:
                _raise_parser_error(
                    parser, f"Invalid broker specified: {broker_name}", context
                )
    else:
        # If no broker specified, use all available brokers
        brokers_to_use = []
        for broker_name in registry.enabled_names():
            if broker_name in BROKER_FUNCTIONS:
                brokers_to_use.append(broker_name)

        if not brokers_to_use:
            raise CliRuntimeError(
                "No broker credentials configured",
                ExitCode.CONFIG_CREDENTIAL_MISSING,
            )

    def order_envelope(selected_brokers: list[str]) -> dict[str, Any]:
        return {
            "action": args.action,
            "quantity": args.quantity,
            "ticker": ticker,
            "price": args.price,
            "selected_brokers": selected_brokers,
        }

    if context.mock_brokers:
        order = order_envelope(brokers_to_use)
        if context.output_format != "json":
            print(
                f"\nMOCK {args.action.upper()} {args.quantity} {ticker} @ ${args.price if args.price else 'market'}"
            )
            print("Mock mode: no live broker calls were executed")
        return ExitCode.SUCCESS, {
            "mock": True,
            "order": order,
            "results": _mock_batch_results([order]),
            "messages": ["Mock mode: no live broker calls were executed"],
        }

    messages = MessageSink(context)
    submission = await submit(
        [
            Order(
                action=args.action,
                quantity=args.quantity,
                ticker=ticker,
                price=args.price,
                brokers=tuple(brokers_to_use),
                accounts=account_selection or None,
                split_ratio=getattr(args, "split_ratio", None) or None,
            )
        ],
        brokerage=brokerage or await live_brokerage(),
        context=context,
        store_path=store_path(args),
        messages=messages,
    )
    (outcome,) = submission.outcomes
    validation_skipped = [s.as_dict() for s in outcome.validation_skipped]

    if not outcome.validated:
        if context.output_format != "json":
            print("All brokers failed pre-flight validation; nothing to execute")
        return ExitCode.CONFIG_CREDENTIAL_MISSING, {
            "mock": context.mock_brokers,
            "order": order_envelope(brokers_to_use),
            "results": {
                "successful": 0,
                "failed": 0,
                "skipped": len(validation_skipped),
                "statuses": [
                    {
                        "ticker": ticker,
                        "action": args.action,
                        "successful": [],
                        "failed": [],
                        "skipped": [s["broker"] for s in validation_skipped],
                    }
                ],
            },
            "validation_skipped": validation_skipped,
            "messages": messages.lines,
        }

    # One order: every broker the operator selected shows up in its status,
    # whether it executed, failed pre-flight, or sat out account discovery.
    results = tally(submission.completed)
    skipped = outcome.validation_skipped + outcome.discovery_skipped
    results["skipped"] = len(skipped)
    results["statuses"][0]["skipped"].extend(s.broker for s in skipped)

    if context.output_format != "json":
        print_summary(results)

    return compute_trade_exit_code(results), {
        "mock": context.mock_brokers,
        "dry_run": submission.dry_run,
        "order": order_envelope(outcome.validated),
        "results": results,
        "validation_skipped": validation_skipped,
        "discovery_skipped": [s.as_dict() for s in outcome.discovery_skipped],
        "messages": messages.lines,
    }
