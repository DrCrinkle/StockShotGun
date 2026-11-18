"""`automate`: ingest a chat recap, turn due buy signals and pending sell
triggers into orders, run them through the shared submission flow
(`orders.submission`), and mark each signal executed once its orders placed."""

from collections import defaultdict
from datetime import datetime
from typing import Any

from cli_runtime import CliRuntimeError, ExitCode
from rsa_domain.service import RsaService
from brokers import holdings as holdings_reader, registry
from brokers.accounts import is_blind
from execution.sell_plan import scoped_sell_legs
from cli.common import (
    Brokerage,
    MessageSink,
    raise_parser_error,
    brokerage_for,
    check_brokers,
    is_rehearsal,
    render_submission,
    store_path,
    submit,
)
from orders.submission import Emit, Order, OrderOutcome
from rsa_domain.dates import in_year

# Where an order came from: ("buy", buy_signals.id) or ("sell", trigger id).
Source = tuple[str, int]
# Where an order must place: (broker, account id), or (broker, None) when
# the order names no account at that broker.
Target = tuple[str, str | None]


def _targets(order: Order) -> set[Target]:
    accounts = order.accounts or {}
    return {
        (broker, account_id)
        for broker in order.brokers
        for account_id in (accounts.get(broker) or [None])
    }


async def _sell_orders(
    engine: Any, ticker: str, brokers: list[str], say: Emit
) -> list[Order]:
    """The sell orders that sell every whole share of `ticker` held at
    `brokers`; a fraction is not sold here.

    An account-scoped broker sells each account's own whole shares in that
    account (`scoped_sell_legs`, the sizing `sell_arrived` uses), so an
    account holding none is never asked to sell. An account-blind broker gets
    one blind order of its total, which its trade fn places in every account.
    A broker whose holdings cannot be read is reported and left out.
    """
    read = await engine.get_holdings(ticker, brokers)
    orders: list[Order] = []
    for entry in read["brokers"]:
        broker = entry["broker"]
        if not entry.get("ok"):
            say(f"⚠ Holdings lookup failed for {ticker} on {broker}: {entry.get('error')}")
            continue
        spec = registry.get(broker)
        if spec is not None and spec.account_scoped_trade:
            whole: dict[str, float] = {}
            for account_id, qty in holdings_reader.quantity_by_account(
                entry["holdings"], ticker
            ).items():
                if is_blind(account_id):
                    # No account is named, so there is no account to sell in.
                    say(f"⚠ {broker} reported {ticker} under no account; not sold")
                    continue
                whole[account_id] = float(int(qty))
            for qty, account_ids in scoped_sell_legs(whole).items():
                orders.append(_sell(ticker, int(qty), broker, {broker: account_ids}))
            continue
        total = int(holdings_reader.total_quantity(entry["holdings"], ticker))
        if total > 0:
            orders.append(_sell(ticker, total, broker, None))
    return orders


def _sell(
    ticker: str, quantity: int, broker: str, accounts: dict[str, list[str]] | None
) -> Order:
    return Order(
        action="sell",
        quantity=quantity,
        ticker=ticker,
        price=None,
        brokers=(broker,),
        accounts=accounts,
    )


async def run_automate(
    args, parser, context, brokerage: Brokerage | None = None
):
    if not args.recap_file:
        raise_parser_error(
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
        raise_parser_error(
            parser, f"today override must be an MM/DD date this year: {exc}", context
        )
    today_mmdd = today_date.strftime("%m/%d")
    rsa = RsaService(store_path(args))
    _, ingestion = rsa.ingest_recap(recap_text, now)
    due_buys = rsa.due_buys(today_date)
    pending_sells = rsa.pending_sells()
    available_brokers = registry.enabled_names()
    buy_brokers = (
        check_brokers(args.broker, parser, context) if args.broker else available_brokers
    )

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
                ticker=signal.ticker,
                price=None,
                brokers=tuple(buy_brokers),
            )
        )
        sources.append(("buy", signal.id))

    for trigger in pending_sells:
        if args.broker:
            selected_brokers = args.broker
        elif trigger.brokers:
            selected_brokers = [b for b in trigger.brokers if b in available_brokers]
        else:
            selected_brokers = available_brokers

        if not selected_brokers:
            continue

        # A dry run reads real holdings, so the rehearsal sells what the
        # live run would.
        brokerage = brokerage or await brokerage_for(context)
        await brokerage.init_sessions(selected_brokers)
        for order in await _sell_orders(
            brokerage.engine, trigger.ticker, selected_brokers, messages
        ):
            orders.append(order)
            sources.append(("sell", trigger.id))

    if not orders:
        return ExitCode.SUCCESS, {
            "automation": True,
            "message": "No due actions generated from recap",
            "ingestion": ingestion,
            "today_mmdd": today_mmdd,
            "generated_orders": 0,
        }

    # A source is executed once every target it was sent to placed: each
    # named account, and at least one leg at each broker sent no account.
    # A sell trigger spans several orders (one per broker, and per quantity
    # at an account-scoped broker), so the full expected set is known only
    # across all of its orders.
    expected: dict[Source, set[Target]] = defaultdict(set)
    for order, source in zip(orders, sources):
        expected[source].update(_targets(order))
    placed: dict[Source, set[Target]] = defaultdict(set)
    marked: dict[str, list[int]] = {"buy": [], "sell": []}

    def mark_when_complete(outcome: OrderOutcome) -> None:
        """Runs right after each order executes, so a later order that is
        rejected or raises cannot leave this one's signal pending to be
        placed again on the next run. A rehearsal placed nothing."""
        if is_rehearsal(context) or outcome.rejected:
            return
        source = sources[outcome.index]
        for leg in outcome.legs:
            if leg.ok:
                placed[source].update({(leg.broker, leg.account_id), (leg.broker, None)})
        kind, source_id = source
        if source_id in marked[kind] or not expected[source] <= placed[source]:
            return
        if kind == "buy":
            rsa.mark_buy_executed(source_id, now)
        else:
            rsa.mark_sell_executed(source_id, now)
        marked[kind].append(source_id)

    submission = await submit(
        orders,
        brokerage=brokerage or await brokerage_for(context),
        context=context,
        store_path=store_path(args),
        messages=messages,
        on_executed=mark_when_complete,
    )
    validation_skipped = [s.as_dict() for s in submission.validation_skipped]
    # Skips are counted, not listed in the per-order statuses.
    exit_code, results = render_submission(submission, context, nothing_proposed=None)

    if not submission.proposed:
        return exit_code, {
            "automation": True,
            "ingestion": ingestion,
            "today_mmdd": today_mmdd,
            "generated_orders": len(orders),
            "executed_buy_signals": [],
            "executed_sell_triggers": [],
            "results": results,
            "validation_skipped": validation_skipped,
            "messages": messages.lines,
        }

    return exit_code, {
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
