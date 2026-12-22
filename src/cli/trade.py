"""`buy` / `sell`: one order across the selected brokers, through the shared
submission flow (`orders.submission`), rendered as the trade envelope."""

from typing import Any

from cli_runtime import CliRuntimeError, ExitCode
from cli.account_selector import AccountSelectorError, parse_account_selectors
from cli.common import (
    Brokerage,
    MessageSink,
    raise_parser_error,
    brokerage_for,
    check_brokers,
    render_submission,
    run_label,
    selected_brokers,
    store_path,
    submit,
)
from orders.submission import Order


async def run_trade(
    args, parser, context, brokerage: Brokerage | None = None
) -> tuple[ExitCode, dict[str, Any]]:
    if not all([args.quantity, args.ticker]):
        raise_parser_error(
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

    if args.broker:
        brokers_to_use = check_brokers(args.broker, parser, context)
        # Both flags given: the two must agree. Silently taking the union
        # would widen the order past what the operator asked for (a token
        # minted for brokers they did not name); silently dropping the
        # selector would narrow it. Neither is ours to decide — say so.
        outside = sorted(b for b in account_selection if b not in brokers_to_use)
        if outside:
            raise CliRuntimeError(
                f"--account names {', '.join(outside)}, which --broker does not "
                f"select ({', '.join(brokers_to_use)}). Add them to --broker, or "
                "drop --broker and let --account choose the brokers.",
                ExitCode.INVALID_ARGS,
            )
    elif account_selection:
        # `--account` implies `--broker` (specs/account-scoped-brokers.md).
        # Otherwise every OTHER broker would stay at full fan-out and
        # `--account Fennel:X` would mint a token for the whole estate.
        brokers_to_use = check_brokers(list(account_selection), parser, context)
    else:
        brokers_to_use = selected_brokers(None, parser, context)

    def order_envelope(selected_brokers: list[str]) -> dict[str, Any]:
        return {
            "action": args.action,
            "quantity": args.quantity,
            "ticker": ticker,
            "price": args.price,
            "selected_brokers": selected_brokers,
        }

    if context.output_format != "json":
        print(
            f"\n{run_label(context)}{args.action.upper()} "
            f"{args.quantity} {ticker} @ ${args.price if args.price else 'market'} "
            f"across {len(brokers_to_use)} broker(s): {', '.join(brokers_to_use)}\n"
        )
    reason = getattr(args, 'force_reconcile', None)
    if reason is not None:
        import sys
        from dataclasses import replace
        if (args.action != 'buy' or context.non_interactive or not sys.stdin.isatty()
                or context.dry_run or context.mock_brokers or not reason.strip()
                or len(brokers_to_use) != 1 or not account_selection
                or len(account_selection.get(brokers_to_use[0], [])) != 1):
            raise_parser_error(parser, 'Reconciliation requires a reason and one explicit live CLI buy account', context)
        broker = brokerage or await brokerage_for(context)
        brokerage = replace(broker, engine=replace(broker.engine, reconcile_reason=reason.strip()))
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
        brokerage=brokerage or await brokerage_for(context),
        context=context,
        store_path=store_path(args),
        messages=messages,
    )
    (outcome,) = submission.outcomes
    validation_skipped = [s.as_dict() for s in outcome.validation_skipped]
    # One order: every broker the operator selected shows up in its status,
    # whether it executed, failed pre-flight, or sat out account discovery.
    exit_code, results = render_submission(
        submission,
        context,
        nothing_proposed="All brokers failed pre-flight validation or account discovery; nothing to execute",
        list_skips=True,
    )

    if not submission.proposed:
        return exit_code, {
            "mock": context.mock_brokers,
            "order": order_envelope(brokers_to_use),
            "results": results,
            "validation_skipped": validation_skipped,
            "discovery_skipped": [s.as_dict() for s in outcome.discovery_skipped],
            "messages": messages.lines,
        }

    return exit_code, {
        "mock": context.mock_brokers,
        "dry_run": submission.dry_run,
        "order": order_envelope(outcome.validated),
        "results": results,
        "validation_skipped": validation_skipped,
        "discovery_skipped": [s.as_dict() for s in outcome.discovery_skipped],
        "messages": messages.lines,
    }
