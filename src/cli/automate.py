"""`automate`: ingest a chat recap, turn due buy signals and pending sell
triggers into orders, run them through the shared submission flow
(`orders.submission`), and mark each signal executed once nothing it needs is
still owed.

A source (a buy signal or a sell trigger) is sent to targets: a broker, or
one account at an account-scoped broker. What each source needs and what
placed for it is kept in the RSA store (`RsaService.source_targets`), so a
run sends a source's order only to targets still owed, and a target that
placed is never sent it again, whichever process runs next.

- What a source needs: every configured broker any run selected for it
  (`--broker`, the recap's broker list, else every enabled broker). A
  narrower `--broker` narrows what a run attempts, never what is needed.
- A broker that is not configured is never needed; one already needed that
  is no longer configured, or that the registry no longer enables, is
  released (given up, said in the run's messages), so no source waits
  forever on a broker that cannot be reached. Whether a broker can be used
  is `Brokerage.configured`'s decision alone: names from the store (a
  trigger's broker list, owed targets) reach it as recorded.
- A source that never needed a broker (every one it names is unconfigured
  or gone) placed nothing, so nothing closes it here; every run says so and
  what would (a broker configured for it, or for a sell, a new stock-back
  line superseding the trigger).
- Owed and retried next run: a broker that failed pre-flight or account
  discovery, whose legs are known not to have placed, whose holdings could
  not be read, or that reported shares under no account at an account-scoped
  broker.
- Held, never resent until reconciled: a broker with any leg whose outcome is
  unknown, or whose run died before recording one.
- A source is executed once every broker it needs is done or released, and
  something placed for it (a broker, or one account at a scoped broker). A sell broker read with nothing left to sell
  counts as done for that run only: shares may still arrive.
- A rehearsal (`--dry-run`, `--mock-brokers`) runs against a throwaway copy
  of the store, so it ingests, plans and sizes like a live run and leaves
  the store untouched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable

from cli_runtime import CliRuntimeError, ExitCode
from rsa_domain.service import RsaService, SourceTargets, TargetState
from brokers import holdings as holdings_reader, registry
from brokers.accounts import is_blind
from execution.sell_plan import blind_sell_quantity, scoped_sell_legs
from cli.common import (
    Brokerage,
    MessageSink,
    raise_parser_error,
    brokerage_for,
    is_rehearsal,
    render_submission,
    selected_brokers,
    store_path,
    submit,
)
from execution.engine import UnknownAccountError
from orders.submission import Emit, Order, OrderOutcome, OrderRefused
from rsa_domain.dates import in_year, is_mmdd

# Whether a broker is sent one leg per account: the engine's answer
# (`ExecutionEngine.account_scoped`), the same flag that made the legs, so
# what automate records always matches what was sent.
Scoped = Callable[[str], bool]


@dataclass
class _SourceRun:
    """One source in this run: what is recorded for it, what this run sends
    it, and what came back."""

    kind: str  # "buy" | "sell"
    source_id: int
    ticker: str
    targets: SourceTargets
    ratio: str | None = None
    split_date: str | None = None
    # Broker -> the accounts this run's orders must place in there, or None
    # for "the broker as a whole" (a blind broker, or a buy at an
    # account-scoped broker that goes to every account discovery finds).
    sent: dict[str, set[str] | None] = field(default_factory=dict)
    # Sell brokers read this run with nothing left to sell.
    nothing_to_sell: set[str] = field(default_factory=set)
    # Scoped sell brokers that reported shares under no account: whatever
    # their named accounts sell, the broker is not done.
    unnamed: set[str] = field(default_factory=set)
    placed_now: dict[str, set[str]] = field(default_factory=dict)
    done_now: set[str] = field(default_factory=set)
    closed: bool = False

    @property
    def label(self) -> str:
        return f"{self.ticker} {self.kind} #{self.source_id}"

    def complete(self, broker: str) -> bool:
        return (
            self.targets.brokers.get(broker) in ("done", "released")
            or broker in self.done_now
            or broker in self.nothing_to_sell
        )

    @property
    def placed_any(self) -> bool:
        return (
            self.targets.any_done
            or any(self.targets.placed_accounts.values())
            or bool(self.done_now)
            or any(self.placed_now.values())
        )

    def closable(self) -> bool:
        return self.placed_any and all(self.complete(broker) for broker in self.targets.brokers)

    def still_owed(self) -> list[str]:
        return [b for b in self.targets.owed() if not self.complete(b)]


def _record_outcome(run: _SourceRun, outcome: OrderOutcome, scoped: Scoped) -> list[TargetState]:
    """The target states one executed order leaves behind, and which brokers
    it completed. Granularity is the broker's own: a blind broker places one
    order across its accounts, so any placed leg there means the broker
    placed; an account-scoped broker places per account.

    Total by design: it runs after the order placed, so it never raises. A
    leg that names no account at a scoped broker (the engine never sends one,
    `ExecutionEngine._discover_accounts`) is read at the broker's level, as a
    blind broker's would be: placed means the broker is done and is never
    sent this source again."""
    states: list[TargetState] = []
    legs_by_broker: dict[str, list[Any]] = {}
    for leg in outcome.legs:
        legs_by_broker.setdefault(leg.broker, []).append(leg)
    for broker, legs in legs_by_broker.items():
        if broker not in run.sent:
            continue
        blind_legs = [leg for leg in legs if is_blind(leg.account_id)]
        if not scoped(broker) or blind_legs:
            if any(leg.ok for leg in legs):
                run.done_now.add(broker)
            if scoped(broker):
                states.extend(
                    (broker, leg.account_id, "placed" if leg.ok else "failed", None)
                    for leg in legs
                    if not is_blind(leg.account_id)
                )
            continue
        placed = run.placed_now.setdefault(broker, set())
        for leg in legs:
            if leg.ok:
                placed.add(leg.account_id)
            states.append((broker, leg.account_id, "placed" if leg.ok else "failed", None))
        expected = run.sent[broker]
        if broker in run.unnamed:
            continue
        if expected is None:
            if all(leg.ok for leg in legs):
                run.done_now.add(broker)
        elif expected <= placed | run.targets.placed_accounts.get(broker, set()):
            run.done_now.add(broker)
    for skip in outcome.account_skips:
        broker = skip['broker']
        if broker in run.sent and scoped(broker):
            # A skipped sibling did not place. Keep the exact account owed.
            run.done_now.discard(broker)
            states.append((broker, str(skip['account_id']), 'failed', str(skip['reason']).split(':')[0]))
    states.extend((broker, "", "done", None) for broker in sorted(run.done_now))
    return states


def _stuck(kind: str, targets: SourceTargets) -> str:
    """Why a source with nothing owed and nothing placed stays pending, and
    what would move it, by cause. Release is final, so configuring a
    released broker again moves nothing."""
    if not targets.brokers:
        closes = "a broker for it is configured" + (
            " or a new stock-back line replaces it" if kind == "sell" else ""
        )
        return f"no configured broker to send it to; still pending until {closes}"
    if kind == "sell":
        # A sell needs only the brokers its trigger names (or a run-wide `--broker`
        # names), and every one of them is given up.
        return (
            "every broker it needed was released and nothing was sold; still pending "
            "until a new stock-back line replaces it"
        )
    # A buy needs every configured broker a run selects, so one not yet
    # given up becomes owed the next run that selects it.
    return (
        "every broker it needed was released and nothing was bought; still pending "
        "until a run selects a configured broker it has not given up"
    )


def _sell_selection(trigger_brokers: list[str], requested: list[str] | None, available: list[str]) -> list[str]:
    """`--broker`, else every broker the trigger names, as named (one the
    registry no longer enables included: whether a broker can be used is
    `configured`'s decision, not this one's), else every enabled broker."""
    if requested:
        return list(requested)
    if trigger_brokers:
        return list(trigger_brokers)
    return list(available)


async def _plan_sells(engine: Any, run: _SourceRun, brokers: list[str], say: Emit) -> list[Order]:
    """The sell orders that sell every whole share of the ticker still owed
    at `brokers`; a fraction is not sold here.

    An account-scoped broker sells each account's own whole shares in that
    account (`scoped_sell_legs`, the sizing `sell_arrived` uses), skipping
    accounts that already sold for this trigger; an account holding none is
    never asked to sell. An account-blind broker gets only a common per-account quantity. A broker whose
    holdings cannot be read, or that reports shares under no account at an
    account-scoped broker, is reported and stays owed.
    """
    ticker = run.ticker
    read = await engine.get_holdings(ticker, brokers)
    orders: list[Order] = []
    for entry in read["brokers"]:
        broker = entry["broker"]
        if not entry.get("ok"):
            say(f"⚠ Holdings lookup failed for {ticker} on {broker}: {entry.get('error')}; still owed")
            continue
        if engine.account_scoped(broker):
            sold = run.targets.placed_accounts.get(broker, set()) | run.targets.released_accounts.get(
                broker, set()
            )
            whole: dict[str, float] = {}
            for account_id, qty in holdings_reader.quantity_by_account(
                entry["holdings"], ticker
            ).items():
                if is_blind(account_id):
                    # No account is named, so there is no account to sell in.
                    say(f"⚠ {broker} reported {ticker} under no account; not sold, still owed")
                    run.unnamed.add(broker)
                elif account_id not in sold:
                    whole[account_id] = float(int(qty))
            legs = scoped_sell_legs(whole)
            for qty, account_ids in legs.items():
                orders.append(_sell(ticker, int(qty), broker, {broker: account_ids}))
            if legs:
                run.sent[broker] = {a for account_ids in legs.values() for a in account_ids}
            elif broker not in run.unnamed:
                run.nothing_to_sell.add(broker)
            continue
        held = holdings_reader.quantity_by_account(entry['holdings'], ticker, include_empty=True)
        if not any(held.values()):
            run.nothing_to_sell.add(broker)
            continue
        qty = blind_sell_quantity(held)
        if qty is None:
            say(f'⚠ {broker}: unequal {ticker} holdings; cannot target accounts, still owed')
        elif int(qty) > 0:
            orders.append(_sell(ticker, int(qty), broker, None))
            run.sent[broker] = None
        else:
            run.nothing_to_sell.add(broker)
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


def _plan_buy(run: _SourceRun, brokers: list[str], quantity: int, scoped: Scoped) -> list[Order]:
    """One buy order to `brokers`. An account-scoped broker that failed in
    some accounts before is sent only those accounts; one that placed in
    every account it was sent to has nothing left to buy."""
    send: list[str] = []
    accounts: dict[str, list[str]] = {}
    for broker in brokers:
        failed = run.targets.failed_accounts.get(broker)
        if scoped(broker) and failed:
            accounts[broker] = sorted(failed)
            run.sent[broker] = set(failed)
        elif scoped(broker) and run.targets.placed_accounts.get(broker):
            run.done_now.add(broker)
            continue
        else:
            run.sent[broker] = None
        send.append(broker)
    if not send:
        return []
    return [
        Order(
            action="buy",
            quantity=quantity,
            ticker=run.ticker,
            price=None,
            brokers=tuple(send),
            accounts=accounts or None,
            signal_id=run.source_id,
            split_ratio=run.ratio,
            expected_split_date=run.split_date,
        )
    ]


def _release_unlisted_accounts(
    rsa: RsaService,
    order: Order,
    unlisted: UnknownAccountError,
    orders: list[Order],
    order_runs: list[_SourceRun],
    now: datetime,
    say: Emit,
) -> None:
    """A retry named accounts the broker no longer lists, and the engine
    refused the order before anything executed. Release exactly those
    accounts, so the next run does not stop on them again; the order's other
    accounts stay owed."""
    run = next(r for o, r in zip(orders, order_runs) if o is order)
    released = [
        (broker, account_id, "released", "no longer listed at the broker")
        for broker, account_ids in unlisted.unknown.items()
        for account_id in account_ids
    ]
    rsa.set_target_states(run.kind, run.source_id, released, now)
    for broker, account_id, *_ in released:
        say(f"⚠ {run.label}: released {broker}:{account_id}, which the broker no longer lists")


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
    buy_brokers = selected_brokers(args.broker, parser, context)
    service = RsaService(store_path(args))
    if is_rehearsal(context):
        with service.rehearsal() as rehearsal:
            return await _automate(
                rehearsal, recap_text, now, today_date, buy_brokers, args, context, brokerage
            )
    return await _automate(
        service, recap_text, now, today_date, buy_brokers, args, context, brokerage
    )


async def _automate(
    rsa: RsaService,
    recap_text: str,
    now: datetime,
    today_date: date,
    buy_brokers: list[str],
    args: Any,
    context: Any,
    brokerage: Brokerage | None,
) -> tuple[ExitCode, dict[str, Any]]:
    import math
    from dataclasses import replace
    limits: dict[tuple[str, str], float] = {}
    for value in getattr(args, 'order_limit', None) or []:
        try:
            action, pair = value.split(':', 1)
            ticker, raw = pair.split('=', 1)
            bound = float(raw)
            key = (action, ticker.strip().upper())
            if action not in ('buy', 'sell') or not key[1] or key in limits or not math.isfinite(bound) or bound <= 0:
                raise ValueError
            limits[key] = bound
        except ValueError as exc:
            raise CliRuntimeError('Expected a unique --order-limit buy:XYZ=5 or sell:XYZ=5', ExitCode.INVALID_ARGS) from exc
    today_mmdd = today_date.strftime("%m/%d")
    recap, ingestion = rsa.ingest_recap(recap_text, now)
    available = registry.enabled_names()
    messages = MessageSink(context)
    for buy in recap.upcoming:
        if buy.date_mmdd and not is_mmdd(buy.date_mmdd):
            messages(
                f"⚠ BUY {buy.ticker}: the recap date {buy.date_mmdd!r} cannot be read, so it will "
                "never be bought; correct the date in the recap (MM/DD) and run it again"
            )
    rehearsal = is_rehearsal(context)

    # (kind, id, ticker, brokers this run selects for it)
    due = {s.id: s for s in rsa.due_buys(today_date)}
    selections: list[tuple[str, int, str, list[str]]] = [
        ("buy", signal.id, signal.ticker, list(buy_brokers)) for signal in due.values()
    ] + [
        ("sell", trigger.id, trigger.ticker, _sell_selection(trigger.brokers, args.broker, available))
        for trigger in rsa.pending_sells()
    ]
    # A broker a source is owed at that the registry no longer enables can
    # never be selected (`--broker` refuses it, the default is the enabled
    # brokers), so it is never "not selected this run": every run asks
    # `configured` about it, and the release below gives it up.
    selections = [
        (
            kind,
            source_id,
            ticker,
            selection
            + [
                b
                for b in rsa.source_targets(kind, source_id).owed()
                if b not in available and b not in selection
            ],
        )
        for kind, source_id, ticker, selection in selections
    ]
    runs: list[_SourceRun] = []
    orders: list[Order] = []
    order_runs: list[_SourceRun] = []  # index-aligned with `orders`
    # Bound with the brokerage below; an order exists only once it is.
    scoped: Scoped

    def close(run: _SourceRun) -> None:
        if run.closed or rehearsal or not run.closable():
            return
        run.closed = rsa.finish_source(run.kind, run.source_id, run.nothing_to_sell, now)
        if not run.closed:
            run.targets = rsa.source_targets(run.kind, run.source_id)

    if selections:
        brokerage = brokerage or await brokerage_for(context)
        scoped = brokerage.engine.account_scoped
        asked = {b for *_, brokers in selections for b in brokers}
        configured = await brokerage.configured(sorted(asked))

        def why_not(broker: str) -> str:
            # Why `configured` left a broker out, for the run's messages.
            return "no longer registered" if broker not in available else "not configured"

        unregistered = sorted(b for b in asked - configured if why_not(b) == "no longer registered")
        unconfigured = sorted(asked - configured - set(unregistered))
        if unregistered:
            messages(f"⚠ No longer registered, left out: {', '.join(unregistered)}")
        if unconfigured:
            messages(f"⚠ Not configured, left out: {', '.join(unconfigured)}")

        for kind, source_id, ticker, selection in selections:
            rsa.need_brokers(kind, source_id, [b for b in selection if b in configured], now)
            targets = rsa.source_targets(kind, source_id)
            released = [b for b in targets.owed() if b in selection and b not in configured]
            if released:
                rsa.set_target_states(
                    kind,
                    source_id,
                    [(b, "", "released", why_not(b)) for b in released],
                    now,
                )
                targets = rsa.source_targets(kind, source_id)
            run = _SourceRun(kind, source_id, ticker, targets)
            if kind == 'buy':
                run.ratio = due[source_id].ratio
                run.split_date = due[source_id].expected_split_date
            runs.append(run)
            for name, state in targets.brokers.items():
                if state == 'held':
                    messages(f'⚠ {run.label}: {name} dispatch unresolved; reconcile before retrying')
            for broker in released:
                gone = "registered" if why_not(broker) == "no longer registered" else "configured"
                messages(f"⚠ {run.label}: released {broker}, which is no longer {gone}")

            attempt = [b for b in targets.owed() if b in selection]
            for broker in targets.owed():
                if broker not in selection:
                    messages(f"⚠ {run.label}: still owed at {broker} (not selected this run)")
            if not targets.owed() and not run.placed_any and 'held' not in targets.brokers.values():
                # Stuck: nothing to send and nothing placed, so this run
                # cannot close it. Every run says so, and what would.
                messages(f"⚠ {run.label}: {_stuck(kind, targets)}")

            if kind == "buy":
                planned = _plan_buy(run, attempt, max(1, args.default_qty), scoped)
            elif attempt:
                # A dry run reads real holdings, so the rehearsal sells what
                # the live run would.
                await brokerage.init_sessions(attempt)
                planned = await _plan_sells(brokerage.engine, run, attempt, messages)
            else:
                planned = []
            if run.done_now:
                rsa.set_target_states(
                    kind, source_id, [(b, "", "done", None) for b in sorted(run.done_now)], now
                )
            orders.extend(replace(o, price=limits.get((o.action, o.ticker))) for o in planned)
            order_runs.extend(run for _ in planned)
            close(run)

    unsent: list[dict[str, Any]] = []

    def claim(outcome: OrderOutcome) -> bool:
        """Hold the order's brokers for it, or leave it unsent: an earlier
        order this run ended with an unknown outcome there, or another run
        took them. The other brokers' orders still go."""
        if rehearsal:
            return True
        run = order_runs[outcome.index]
        proposal = outcome.proposal
        assert proposal is not None
        if rsa.claim_targets(run.kind, run.source_id, proposal['accounts_by_broker'],
                             proposal['proposal_id'], datetime.now()):
            return True
        run.targets = rsa.source_targets(run.kind, run.source_id)
        brokers = list(proposal['accounts_by_broker'])
        unsent.append(dict(kind=run.kind, id=run.source_id, ticker=run.ticker,
                           quantity=outcome.order.quantity, brokers=brokers))
        held = any(run.targets.brokers.get(b) == 'held' for b in brokers)
        why = ('an earlier order there is unresolved; reconcile before retrying' if held
               else 'another run changed what is owed after this one planned it')
        messages(f"⚠ {run.label}: {', '.join(brokers)} not sent "
                 f"(quantity {outcome.order.quantity}): {why}")
        return False

    def record(outcome: OrderOutcome) -> None:
        if rehearsal:
            return
        run = order_runs[outcome.index]
        proposal = outcome.proposal
        assert proposal is not None and brokerage is not None
        unknown = {leg.broker for leg in outcome.legs if not leg.ok and leg.reason in (
            'broker_sdk_failure', 'exception', 'broker_outcome_unknown', 'token_already_used'
        )}
        states = _record_outcome(run, outcome, brokerage.engine.account_scoped)
        for broker in proposal['accounts_by_broker']:
            if broker in unknown:
                run.done_now.discard(broker)
                run.targets.brokers[broker] = 'held'
                messages(f'⚠ {run.label}: {broker} outcome unknown; reconcile before retrying')
            elif broker not in run.done_now:
                states.append((broker, '', 'owed', None))
        # A held broker cannot be retried until its uncertain legs are reconciled.
        states = [s for s in states if s[0] not in unknown or s[2] == 'placed']
        rsa.set_target_states(run.kind, run.source_id, states, datetime.now(), proposal['proposal_id'])
        close(run)

    def holds() -> list[dict[str, Any]]:
        return [dict(kind=r.kind, id=r.source_id, ticker=r.ticker,
                     brokers=[b for b, state in r.targets.brokers.items() if state == 'held'])
                for r in runs if 'held' in r.targets.brokers.values()]

    def envelope(**fields: Any) -> dict[str, Any]:
        return {
            "automation": True,
            **({'held': holds()} if holds() else {}),
            **({'unsent': unsent} if unsent else {}),
            **fields,
            "ingestion": ingestion,
            "today_mmdd": today_mmdd,
            "executed_buy_signals": sorted(r.source_id for r in runs if r.closed and r.kind == "buy"),
            "executed_sell_triggers": sorted(
                r.source_id for r in runs if r.closed and r.kind == "sell"
            ),
            "still_owed": [
                {"kind": r.kind, "id": r.source_id, "ticker": r.ticker, "brokers": r.still_owed()}
                for r in runs
                if not r.closed and r.still_owed()
            ],
            "messages": messages.lines,
        }

    if not orders:
        if holds():
            return ExitCode.FULL_BROKER_FAILURE, envelope(message='Reconciliation required', generated_orders=0)
        return ExitCode.SUCCESS, envelope(
            message="No due actions generated from recap", generated_orders=0
        )

    assert brokerage is not None  # orders exist only once a brokerage was chosen
    try:
        submission = await submit(
            orders,
            brokerage=brokerage,
            context=context,
            store_path=rsa.store_path,
            messages=messages,
            before_execute=claim,
            on_executed=record,
        )
    except CliRuntimeError as error:
        if unsent:
            error.details = {**(error.details or {}), 'unsent': unsent}
        refused = error.__cause__
        if (
            not rehearsal
            and isinstance(refused, OrderRefused)
            and isinstance(refused.cause, UnknownAccountError)
        ):
            _release_unlisted_accounts(
                rsa, refused.order, refused.cause, orders, order_runs, now, messages
            )
        raise
    validation_skipped = [s.as_dict() for s in submission.validation_skipped]
    # Skips are counted, not listed in the per-order statuses.
    exit_code, results = render_submission(submission, context, nothing_proposed=None)

    if ((holds() or unsent) and exit_code == ExitCode.SUCCESS) or (
        # An order left unsent is a failure, even when all else was skipped.
        unsent and exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    ):
        exit_code = ExitCode.PARTIAL_BROKER_FAILURE if results['successful'] else ExitCode.FULL_BROKER_FAILURE
    if not submission.proposed:
        return exit_code, envelope(
            generated_orders=len(orders),
            results=results,
            validation_skipped=validation_skipped,
            discovery_skipped=[s.as_dict() for s in submission.discovery_skipped],
        )
    return exit_code, envelope(
        dry_run=submission.dry_run,
        generated_orders=len(submission.proposed),
        results=results,
        validation_skipped=validation_skipped,
        discovery_skipped=[s.as_dict() for s in submission.discovery_skipped],
    )
