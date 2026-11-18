"""`automate`: ingest a chat recap, turn due buy signals and pending sell
triggers into orders, run them through the shared submission flow
(`cli.submission`), and mark each signal executed once its orders placed."""

import json
from collections import defaultdict
from datetime import datetime
from typing import Any

from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
    compute_trade_exit_code,
)
from rsa_domain.recap import AutomationRecapStore  # type: ignore[import-untyped]
from rsa_domain.service import RsaService  # type: ignore[import-untyped]
from brokers import holdings as holdings_reader  # type: ignore[import-untyped]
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
from cli.submission import Emit, Order, OrderOutcome, tally
from rsa_domain.dates import in_year  # type: ignore[import-untyped]

# Where an order came from: ("buy", buy_signals.id) or ("sell", trigger id).
Source = tuple[str, int]


async def _whole_shares_held(
    engine: Any, ticker: str, brokers: list[str], say: Emit
) -> dict[str, int]:
    """Whole shares of `ticker` each broker holds; a fraction is not sold here.
    A broker whose holdings cannot be read is reported and left out."""
    read = await engine.get_holdings(ticker, brokers)
    held: dict[str, int] = {}
    for entry in read["brokers"]:
        if not entry.get("ok"):
            say(
                f"⚠ Holdings lookup failed for {ticker} on {entry['broker']}: "
                f"{entry.get('error')}"
            )
            continue
        held[entry["broker"]] = int(holdings_reader.total_quantity(entry["holdings"], ticker))
    return held


async def _run_automate_from_recap(
    args, parser, context, brokerage: Brokerage | None = None
):
    if not args.recap_file:
        _raise_parser_error(
            parser, "--recap-file is required for automate action", context
        )

    try:
        with open(args.recap_file, "r", encoding="utf-8") as recap_handle:
            recap_text = recap_handle.read()
    except FileNotFoundError as exc:
        raise CliRuntimeError(
            f"Recap file not found: {args.recap_file}",
            ExitCode.INVALID_ARGS,
            details={"recap_file": args.recap_file},
        ) from exc

    now = datetime.now()
    try:
        today_date = in_year(args.today_mmdd, now.year) if args.today_mmdd else now.date()
    except ValueError as exc:
        _raise_parser_error(
            parser, f"today override must be an MM/DD date this year: {exc}", context
        )
    today_mmdd = today_date.strftime("%m/%d")
    _, ingestion = RsaService(store_path(args)).ingest_recap(recap_text, now)
    store = AutomationRecapStore(store_path(args))

    try:
        due_buys = store.get_due_buy_signals(today_date)
        pending_sells = store.get_pending_sell_triggers()
        available_brokers = _default_brokers_for_trade()

        if args.broker:
            for broker_name in args.broker:
                if broker_name not in BROKER_FUNCTIONS:
                    _raise_parser_error(
                        parser, f"Invalid broker specified: {broker_name}", context
                    )
            buy_brokers = args.broker
        else:
            buy_brokers = available_brokers

        messages = MessageSink(context)
        orders: list[Order] = []
        sources: list[Source] = []  # index-aligned with `orders`

        for signal in due_buys:
            if not buy_brokers:
                continue
            orders.append(
                Order(
                    action="buy",
                    quantity=max(1, args.default_qty),
                    ticker=signal["ticker"],
                    price=None,
                    brokers=tuple(buy_brokers),
                )
            )
            sources.append(("buy", int(signal["id"])))

        for trigger in pending_sells:
            trigger_brokers = json.loads(trigger["brokers_json"])
            if args.broker:
                selected_brokers = args.broker
            elif trigger_brokers:
                selected_brokers = [
                    b
                    for b in trigger_brokers
                    if b in BROKER_FUNCTIONS and b in available_brokers
                ]
            else:
                selected_brokers = available_brokers

            if not selected_brokers:
                continue

            # A mock run reads nothing; a dry run reads real holdings, so the
            # rehearsal sells what the live run would.
            if context.mock_brokers:
                quantities = {b: max(1, args.default_qty) for b in selected_brokers}
            else:
                brokerage = brokerage or await live_brokerage()
                await brokerage.init_sessions(selected_brokers)
                quantities = await _whole_shares_held(
                    brokerage.engine, trigger["ticker"], selected_brokers, messages
                )

            # One order per broker, so a broker holding nothing is not asked to sell.
            for broker_name, quantity in quantities.items():
                if quantity <= 0:
                    continue
                orders.append(
                    Order(
                        action="sell",
                        quantity=quantity,
                        ticker=trigger["ticker"],
                        price=None,
                        brokers=(broker_name,),
                    )
                )
                sources.append(("sell", int(trigger["id"])))

        if not orders:
            return ExitCode.SUCCESS, {
                "automation": True,
                "message": "No due actions generated from recap",
                "ingestion": ingestion,
                "today_mmdd": today_mmdd,
                "generated_orders": 0,
            }

        if context.mock_brokers:
            return ExitCode.SUCCESS, {
                "automation": True,
                "mock": True,
                "ingestion": ingestion,
                "today_mmdd": today_mmdd,
                "generated_orders": len(orders),
                "results": _mock_batch_results(
                    [{"selected_brokers": list(o.brokers)} for o in orders]
                ),
            }

        # A source is executed once every broker it was sent to placed at
        # least one leg. A sell trigger spans one order per broker, so the
        # full expected set is known only across all of its orders.
        expected: dict[Source, set[str]] = defaultdict(set)
        for order, source in zip(orders, sources):
            expected[source].update(order.brokers)
        placed: dict[Source, set[str]] = defaultdict(set)
        marked: dict[str, list[int]] = {"buy": [], "sell": []}

        def mark_when_complete(outcome: OrderOutcome) -> None:
            """Runs right after each order executes, so a later order that is
            rejected or raises cannot leave this one's signal pending to be
            placed again on the next run. A rehearsal placed nothing."""
            if context.dry_run or outcome.rejected:
                return
            source = sources[outcome.index]
            placed[source].update(outcome.placed_brokers)
            kind, source_id = source
            if source_id in marked[kind] or not expected[source] <= placed[source]:
                return
            if kind == "buy":
                store.mark_buy_signals_executed([source_id], now)
            else:
                store.mark_sell_triggers_executed([source_id], now)
            marked[kind].append(source_id)

        submission = await submit(
            orders,
            brokerage=brokerage or await live_brokerage(),
            context=context,
            store_path=store_path(args),
            messages=messages,
            on_executed=mark_when_complete,
        )
        validation_skipped = [s.as_dict() for s in submission.validation_skipped]

        if not submission.proposed:
            return ExitCode.CONFIG_CREDENTIAL_MISSING, {
                "automation": True,
                "ingestion": ingestion,
                "today_mmdd": today_mmdd,
                "generated_orders": len(orders),
                "executed_buy_signals": [],
                "executed_sell_triggers": [],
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
            "automation": True,
            "dry_run": submission.dry_run,
            "ingestion": ingestion,
            "today_mmdd": today_mmdd,
            "generated_orders": len(submission.proposed),
            "executed_buy_signals": sorted(marked["buy"]),
            "executed_sell_triggers": sorted(marked["sell"]),
            "results": results,
            "validation_skipped": validation_skipped,
            "discovery_skipped": [s.as_dict() for s in submission.discovery_skipped],
            "messages": messages.lines,
        }
    finally:
        store.close()
