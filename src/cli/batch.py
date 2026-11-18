"""`--from-file` batch: validate a JSON order file, then run every order
through the shared submission flow (`cli.submission`) and render the batch
envelope."""

import json
from typing import Any, cast

from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
    compute_trade_exit_code,
)
from brokers.registry import broker_functions_map  # type: ignore[import-untyped]

# Per-broker functions derived from the broker registry (ADR 0004).
BROKER_FUNCTIONS = broker_functions_map()

from cli.common import (
    Brokerage,
    MessageSink,
    _default_brokers_for_trade,
    _mock_batch_results,
    _raise_parser_error,
    live_brokerage,
    print_summary,
    store_path,
    submit,
)
from cli.submission import Order, tally


def _validate_batch_orders(file_path):
    try:
        with open(file_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError as exc:
        raise CliRuntimeError(
            f"Batch file not found: {file_path}",
            ExitCode.INVALID_ARGS,
            details={"file": file_path},
        ) from exc
    except json.JSONDecodeError as exc:
        raise CliRuntimeError(
            f"Invalid JSON in batch file: {file_path}",
            ExitCode.INVALID_ARGS,
            details={"file": file_path, "error": str(exc)},
        ) from exc

    if isinstance(payload, dict):
        payload = payload.get("orders")

    if not isinstance(payload, list):
        raise CliRuntimeError(
            'Batch file must contain an order list or {"orders": [...]} object',
            ExitCode.INVALID_ARGS,
            details={"file": file_path},
        )

    default_brokers = _default_brokers_for_trade()
    if not default_brokers:
        raise CliRuntimeError(
            "No broker credentials configured",
            ExitCode.CONFIG_CREDENTIAL_MISSING,
        )

    validation_errors = []
    normalized_orders = []
    selected_union = set()

    for index, raw_order in enumerate(payload, start=1):
        prefix = f"order[{index}]"
        if not isinstance(raw_order, dict):
            validation_errors.append(f"{prefix}: must be an object")
            continue

        order = cast("dict[str, Any]", raw_order)
        action = order.get("action")
        quantity = order.get("quantity")
        ticker = order.get("ticker")
        price = order.get("price")
        brokers = order.get("brokers")

        if action not in {"buy", "sell"}:
            validation_errors.append(f"{prefix}: action must be 'buy' or 'sell'")
            continue

        if not isinstance(quantity, int) or quantity <= 0:
            validation_errors.append(f"{prefix}: quantity must be a positive integer")
            continue

        if not isinstance(ticker, str) or not ticker.strip():
            validation_errors.append(f"{prefix}: ticker must be a non-empty string")
            continue

        if price is not None and not isinstance(price, (int, float)):
            validation_errors.append(f"{prefix}: price must be numeric when provided")
            continue

        selected_brokers = default_brokers
        if brokers is not None:
            if not isinstance(brokers, list) or not brokers:
                validation_errors.append(
                    f"{prefix}: brokers must be a non-empty list when provided"
                )
                continue
            invalid_brokers = [name for name in brokers if name not in BROKER_FUNCTIONS]
            if invalid_brokers:
                validation_errors.append(
                    f"{prefix}: invalid brokers: {', '.join(invalid_brokers)}"
                )
                continue
            selected_brokers = brokers

        selected_union.update(selected_brokers)
        normalized_orders.append(
            {
                "action": action,
                "quantity": quantity,
                "ticker": ticker.strip().upper(),
                "price": float(price) if price is not None else None,
                "selected_brokers": selected_brokers,
            }
        )

    if validation_errors:
        raise CliRuntimeError(
            "Batch order validation failed",
            ExitCode.INVALID_ARGS,
            details={"file": file_path, "validation_errors": validation_errors},
        )

    if not normalized_orders:
        raise CliRuntimeError(
            "No valid orders found in batch file",
            ExitCode.INVALID_ARGS,
            details={"file": file_path},
        )

    return normalized_orders, sorted(selected_union)


async def _run_batch_from_file(args, parser, context, brokerage: Brokerage | None = None):
    if args.action not in (None, "buy", "sell"):
        _raise_parser_error(
            parser,
            f"--from-file runs a batch of buy/sell orders; it cannot be combined with {args.action}",
            context,
        )

    orders, brokers_to_use = _validate_batch_orders(args.from_file)
    if args.broker:
        for broker_name in args.broker:
            if broker_name not in BROKER_FUNCTIONS:
                _raise_parser_error(
                    parser, f"Invalid broker specified: {broker_name}", context
                )
        brokers_to_use = args.broker
        for order in orders:
            order["selected_brokers"] = args.broker

    if context.mock_brokers:
        results = _mock_batch_results(orders)
        if context.output_format != "json":
            print(f"\nMOCK BATCH RUN: {len(orders)} order(s)")
        return ExitCode.SUCCESS, {
            "mock": True,
            "batch": True,
            "order_count": len(orders),
            "results": results,
            "messages": ["Mock mode: no live broker calls were executed"],
        }

    if context.output_format != "json":
        print(
            f"\nBATCH RUN: {len(orders)} order(s) across {len(brokers_to_use)} "
            f"broker(s): {', '.join(brokers_to_use)}\n"
        )
    messages = MessageSink(context)
    submission = await submit(
        [
            Order(
                action=order["action"],
                quantity=order["quantity"],
                ticker=order["ticker"],
                price=order["price"],
                brokers=tuple(order["selected_brokers"]),
                split_ratio=getattr(args, "split_ratio", None) or None,
            )
            for order in orders
        ],
        brokerage=brokerage or await live_brokerage(),
        context=context,
        store_path=store_path(args),
        messages=messages,
    )
    validation_skipped = [s.as_dict() for s in submission.validation_skipped]

    if not submission.proposed:
        if context.output_format != "json":
            print("All orders failed pre-flight validation; nothing to execute")
        return ExitCode.CONFIG_CREDENTIAL_MISSING, {
            "batch": True,
            "order_count": len(orders),
            "brokers": brokers_to_use,
            "results": {
                "successful": 0,
                "failed": 0,
                "skipped": len(validation_skipped),
                "statuses": [],
            },
            "validation_skipped": validation_skipped,
            "messages": messages.lines,
        }

    # Skips are counted, not listed in the per-order statuses.
    results = tally(submission.completed)
    results["skipped"] = len(submission.validation_skipped) + len(
        submission.discovery_skipped
    )
    if context.output_format != "json":
        print_summary(results)

    return compute_trade_exit_code(results), {
        "batch": True,
        "dry_run": submission.dry_run,
        "order_count": len(submission.proposed),
        "brokers": brokers_to_use,
        "results": results,
        "validation_skipped": validation_skipped,
        "discovery_skipped": [s.as_dict() for s in submission.discovery_skipped],
        "messages": messages.lines,
    }
