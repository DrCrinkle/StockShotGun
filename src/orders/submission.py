"""The one order-submission flow every order-placing surface runs.

`buy`/`sell`, `--from-file` batch, `automate` and the TUI each hand
`submit_orders` their orders and a sink for progress lines. The flow
initializes the brokers' sessions, runs each broker's pre-flight check,
proposes every order before executing any (so a gate refusal stops the run
before anything is placed), executes, writes the RSA ledger for every placed
buy, and returns a `Submission` the surface only renders.

The agent CLI (`agentic.cli`) runs the same flow in its two steps:
`propose_orders` for `propose`, `execute_stored_proposal` for `execute`
(which may run in another process), and `submit_orders` for `dry-run`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from brokers.accounts import is_blind
from enforcement import GateError
from execution.engine import AccountTargetError, NoBrokerDiscovered
from execution.ports import ExecutionResult, PlaceResult
from orders.rsa_reader import ledger_reader
from rsa_domain.service import RsaService, TradeRefused

DRY_RUN_BANNER = "DRY RUN — full pipeline rehearsal, no orders placed"

# A leg's broker detail is free text from a broker SDK; one line of it is
# enough to say why a leg failed.
_DETAIL_LIMIT = 160

Emit = Callable[[str], None]
BeforeExecute = Callable[["OrderOutcome"], "bool | None"]


@dataclass(frozen=True)
class Order:
    """One order as a surface asks for it, before pre-flight narrows it."""

    action: str  # "buy" | "sell"
    quantity: float
    ticker: str
    price: float | None
    brokers: tuple[str, ...]
    # `--account` selection, broker -> account ids; None means every account.
    accounts: dict[str, list[str]] | None = None
    # Reverse-split ratio for the RSA ledger; None resolves it from a staged signal.
    split_ratio: str | None = None
    signal_id: int | None = None
    expected_split_date: str | None = None

    def __post_init__(self) -> None:
        if self.action not in ("buy", "sell"):
            raise ValueError(f"order action must be buy or sell, not {self.action!r}")
        object.__setattr__(self, "ticker", self.ticker.strip().upper())
        object.__setattr__(self, "brokers", tuple(self.brokers))

    @property
    def label(self) -> str:
        return f"{self.action.upper()} {self.quantity} {self.ticker}"


@dataclass(frozen=True)
class Skip:
    """A broker that sat an order out, and why."""

    broker: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {"broker": self.broker, "reason": self.reason}


def leg_label(broker: str, account_id: str | None) -> str:
    """`Broker` for a blind leg, else `Broker:account`.

    The blind placeholder names no real account, so it is left out;
    multi-account fan-out shows each account.
    """
    if is_blind(account_id):
        return broker
    return f"{broker}:{account_id}"


def render_execution_result(execution: ExecutionResult) -> dict[str, Any]:
    """Render one `ExecutionEngine.execute_order` result as the
    `{successful, failed, skipped, statuses}` dict that
    `cli_runtime.compute_trade_exit_code` and the printers read.

    Counts are per leg (a broker with two accounts counts twice), labelled by
    `leg_label`; `action` comes from the execution's `side`. The engine has
    no skipped leg at execute time (skips happen at pre-flight and propose),
    so `skipped` is always 0, and dry-run renders like live.

    A rejected execution has no legs, so its counts would be 0/0/0, which
    `compute_trade_exit_code` reads as SUCCESS. It is refused here; a caller
    renders a rejection itself (`OrderOutcome.rendered`).
    """
    if execution.is_rejected:
        raise ValueError(
            f"execution {execution.proposal_id} was rejected "
            f"({execution.rejection_reason}); it has no legs to render"
        )
    successful = [leg_label(leg.broker, leg.account_id) for leg in execution.legs if leg.ok]
    failed = [leg_label(leg.broker, leg.account_id) for leg in execution.legs if not leg.ok]
    return {
        "successful": len(successful),
        "failed": len(failed),
        "skipped": 0,
        "statuses": [
            {
                "ticker": execution.ticker,
                "action": execution.side,
                "successful": successful,
                "failed": failed,
                "skipped": [],
            }
        ],
    }


@dataclass
class OrderOutcome:
    """What became of one order. `execution` is the engine's result."""

    index: int  # position in the list handed to `submit_orders`
    order: Order
    validated: list[str]  # brokers that passed pre-flight
    validation_skipped: list[Skip]
    discovery_skipped: list[Skip] = field(default_factory=list)
    proposal: dict[str, Any] | None = None
    execution: ExecutionResult | None = None

    @property
    def executed(self) -> bool:
        return self.execution is not None

    @property
    def rejected(self) -> bool:
        return self.execution is not None and self.execution.is_rejected

    @property
    def legs(self) -> tuple[PlaceResult, ...]:
        return self.execution.legs if self.execution is not None else ()

    @property
    def account_skips(self) -> list[dict[str, Any]]:
        return [entry for entry in (self.proposal or {}).get('skipped_brokers', [])
                if entry.get('account_id') and entry.get('reason') != NoBrokerDiscovered.reason]

    @property
    def placed_brokers(self) -> set[str]:
        """Bare broker names with at least one placed leg (never `Broker:acct`)."""
        return {leg.broker for leg in self.legs if leg.ok}

    def rendered(self) -> dict[str, Any]:
        """This executed order as a `{successful, failed, skipped, statuses}`
        dict (skips excluded).

        A rejected order carries no legs, yet nothing was placed at any broker
        it was proposed to, so it renders as failed at each of them.
        """
        execution = self.execution
        if execution is None:
            raise ValueError(f"order {self.index} never executed; nothing to render")
        if not execution.is_rejected:
            return render_execution_result(execution)
        return {
            "successful": 0,
            "failed": len(self.validated),
            "skipped": 0,
            "statuses": [
                {
                    "ticker": self.order.ticker,
                    "action": self.order.action,
                    "successful": [],
                    "failed": list(self.validated),
                    "skipped": [],
                    "reason": execution.rejection_reason,
                    "detail": execution.rejection_detail,
                }
            ],
        }


@dataclass
class Submission:
    dry_run: bool
    outcomes: list[OrderOutcome]

    @property
    def proposed(self) -> list[OrderOutcome]:
        return [o for o in self.outcomes if o.proposal is not None]

    @property
    def completed(self) -> list[OrderOutcome]:
        """Executed and not rejected by the engine."""
        return [o for o in self.outcomes if o.executed and not o.rejected]

    @property
    def rejection(self) -> OrderOutcome | None:
        return next((o for o in self.outcomes if o.rejected), None)

    @property
    def validation_skipped(self) -> list[Skip]:
        return [s for o in self.outcomes for s in o.validation_skipped]

    @property
    def discovery_skipped(self) -> list[Skip]:
        return [s for o in self.outcomes for s in o.discovery_skipped]

    def results(self, *, list_skips: bool = False) -> dict[str, Any]:
        """`{successful, failed, skipped, statuses}` for the whole run.

        Counts are per leg over the executed orders; `skipped` counts every
        broker that sat an order out (pre-flight or account discovery) plus
        every account the gate dropped.
        `list_skips` also names each order's skipped brokers in its status,
        giving an order that never executed a status of its own.
        """
        statuses: list[dict[str, Any]] = []
        successful = failed = 0
        for outcome in self.outcomes:
            skipped = [s.broker for s in outcome.validation_skipped + outcome.discovery_skipped]
            if outcome.executed:
                rendered = outcome.rendered()
                successful += rendered["successful"]
                failed += rendered["failed"]
                (status,) = rendered["statuses"]
            elif list_skips:
                status = {
                    "ticker": outcome.order.ticker,
                    "action": outcome.order.action,
                    "successful": [],
                    "failed": [],
                    "skipped": [],
                }
            else:
                continue
            if list_skips:
                status["skipped"].extend(skipped)
            if outcome.account_skips:
                status['account_skips'] = outcome.account_skips
            statuses.append(status)
        return {
            "successful": successful,
            "failed": failed,
            "skipped": (len(self.validation_skipped) + len(self.discovery_skipped)
                        + sum(len(o.account_skips) for o in self.outcomes)),
            "statuses": statuses,
        }


class OrderRefused(Exception):
    """`propose_order` refused an order. Proposing runs for every order before
    any executes, so nothing in the run was placed."""

    def __init__(self, order: Order, cause: GateError | AccountTargetError) -> None:
        super().__init__(str(cause))
        self.order = order
        self.cause = cause


def _best_effort(emit: Emit) -> Emit:
    """A progress line is a report, never a step: a sink that fails must not
    stop an order run that may already have placed orders."""

    def say(message: str) -> None:
        try:
            emit(message)
        except Exception:  # noqa: BLE001 — see docstring
            pass

    return say


def _one_line(text: Any) -> str:
    squashed = " ".join(str(text or "").split())
    if len(squashed) > _DETAIL_LIMIT:
        return squashed[: _DETAIL_LIMIT - 3] + "..."
    return squashed


def _leg_line(leg: PlaceResult) -> str:
    label = leg_label(leg.broker, leg.account_id)
    detail = _one_line(leg.detail)
    if leg.ok:
        return f"✓ {label}: {detail or 'placed'}"
    why = " - ".join(part for part in (leg.reason, detail) if part)
    return f"✗ {label}: {why or 'failed'}"


def _discovery_skips(proposal: dict[str, Any]) -> list[Skip]:
    """Brokers account discovery dropped from the proposal (ADR 0007 guard).

    `skipped_brokers` also carries the gate's own per-account skips; only
    `account_discovery_failed` entries are a broker sitting the order out.
    """
    return [
        Skip(str(s.get("broker", "")), str(s.get("detail") or s.get("reason", "")))
        for s in (proposal.get("skipped_brokers") or [])
        if s.get("reason") == NoBrokerDiscovered.reason
    ]


@dataclass(frozen=True)
class LedgerTerms:
    """The split terms a buy is recorded under, or why there are none."""

    ratio: str | None
    split_date: str | None = None  # ISO
    signal_id: int | None = None
    unreadable: Exception | None = None  # the signal store could not be read


def ledger_terms(order: Order, store_path: str) -> LedgerTerms:
    """The order's own `split_ratio`, else the staged signal's terms.

    Read before anything executes: a surface may mark the signal executed as
    soon as its order runs, after which the store no longer offers it.
    """
    if order.signal_id is not None or order.split_ratio:
        return LedgerTerms(order.split_ratio, order.expected_split_date, order.signal_id)
    try:
        terms = RsaService(store_path).split_terms(order.ticker, date.today())
    except Exception as exc:  # noqa: BLE001 — reported when the buy is recorded
        return LedgerTerms(None, unreadable=exc)
    if terms is None:
        return LedgerTerms(None)
    return LedgerTerms(terms.ratio, terms.expected_split_date, terms.signal_id)


async def record_buy(
    engine: Any, outcome: OrderOutcome, terms: LedgerTerms, store_path: str, say: Emit
) -> None:
    """Write a placed buy to the RSA ledger under `terms`, so the sweep and
    `sell_arrived` can see it.

    Never silent and never raises: the order is already placed, so a ledger
    that cannot be written is reported with what to do about it.
    """
    order = outcome.order
    execution = outcome.execution
    if order.action != "buy" or execution is None:
        return
    if execution.dry_run or outcome.rejected or not outcome.placed_brokers:
        return
    if terms.unreadable is not None:
        say(f"⚠ {order.ticker} placed but RSA ledger write failed: {terms.unreadable}")
        return
    if not terms.ratio:
        say(
            f"⚠ {order.ticker} NOT recorded in the RSA ledger: no split ratio. "
            "The sweep cannot sell what it cannot see. Stage a signal for it "
            "(ingest the recap), or on the CLI re-run with --split-ratio "
            "(e.g. --split-ratio 1:100)."
        )
        return

    ratio = terms.ratio
    try:
        recorded = await RsaService(store_path).record_trade(
            ticker=order.ticker,
            split_ratio=ratio,
            execution=execution.as_dict(),
            read_holdings=ledger_reader(engine),
            expected_split_date=terms.split_date,
            signal_id=terms.signal_id,
        )
    except TradeRefused as refused:
        say(f"⚠ {order.ticker} not added to the RSA ledger: {refused}")
        return
    except Exception as exc:  # noqa: BLE001 — the order is placed; report, never lose it
        say(f"⚠ {order.ticker} placed but RSA ledger write failed: {exc}")
        return
    say(
        f"📒 RSA ledger: trade #{recorded.trade_id} {order.ticker} {ratio} "
        f"with {recorded.position_count} position(s)"
    )
    for note in recorded.expansion_notes:
        say(f"   {note}")



def _report_execution(executed: ExecutionResult, label: str, say: Emit) -> None:
    if executed.is_rejected:
        say(
            f"✗ {label} rejected by enforcement gate "
            f"({executed.rejection_reason}): {executed.rejection_detail}"
        )
        return
    for leg in executed.legs:
        say(_leg_line(leg))


async def propose_orders(
    orders: Sequence[Order],
    *,
    engine: Any,
    init_sessions: Callable[[list[str]], Awaitable[Any]],
    dry_run: bool,
    emit: Emit,
) -> list[OrderOutcome]:
    """The first half of the flow: initialize every broker's session, run
    each broker's pre-flight check, and propose every order that has a broker
    left. Nothing executes; an outcome whose `proposal` is None was dropped:
    every broker failed pre-flight (`validation_skipped`) or sat out account
    discovery (`discovery_skipped`).

    Raises `OrderRefused` when the gate refuses any order.
    """
    say = _best_effort(emit)
    if dry_run:
        say(DRY_RUN_BANNER)

    # Account discovery reads the sessions, so they must exist before propose.
    await init_sessions(sorted({b for order in orders for b in order.brokers}))

    outcomes: list[OrderOutcome] = []
    for index, order in enumerate(orders):
        validated, skipped = await engine.validate_targets(
            selected_brokers=list(order.brokers),
            action=order.action,
            quantity=order.quantity,
            ticker=order.ticker,
            price=order.price,
        )
        for broker, reason in skipped:
            say(f"[preflight] ⚠ {broker}: {reason}")
        outcomes.append(
            OrderOutcome(
                index=index,
                order=order,
                validated=list(validated),
                validation_skipped=[Skip(b, r) for b, r in skipped],
            )
        )

    for outcome in outcomes:
        if not outcome.validated:
            continue
        order = outcome.order
        # A broker dropped at pre-flight takes its account selection with it;
        # left in, the engine refuses it as a broker outside the order. A
        # selection naming a broker that was never in the order stays, and is
        # refused.
        dropped = {skip.broker for skip in outcome.validation_skipped}
        accounts = {b: ids for b, ids in (order.accounts or {}).items() if b not in dropped}
        try:
            outcome.proposal = await engine.propose_order(
                ticker=order.ticker,
                qty=order.quantity,
                side=order.action,
                brokers=outcome.validated,
                price=order.price,
                dry_run=dry_run,
                accounts=accounts or None,
            )
        except NoBrokerDiscovered as nothing_left:
            # Dropped like an order every broker failed pre-flight on: the
            # run's other orders still execute.
            outcome.discovery_skipped = [Skip(b, d) for b, d in nothing_left.skips]
        except (GateError, AccountTargetError) as refused:
            # Nothing in this run will execute, so nothing in it holds budget.
            for earlier in outcomes:
                if earlier.proposal is not None:
                    engine.withdraw_proposal(earlier.proposal["proposal_id"])
            raise OrderRefused(order, refused) from refused
        else:
            assert outcome.proposal is not None
            outcome.discovery_skipped = _discovery_skips(outcome.proposal)
            for entry in outcome.account_skips:
                say(f"[eligibility] {entry['broker']} skipped an account: {str(entry['reason']).split(':')[0]}")
        for skip in outcome.discovery_skipped:
            say(f"[discovery] ⚠ {skip.broker} skipped for {order.label}: {skip.reason}")
    return outcomes


async def execute_proposed(
    outcomes: list[OrderOutcome],
    *,
    engine: Any,
    store_path: str,
    dry_run: bool,
    emit: Emit,
    stop_on_rejection: bool,
    before_execute: BeforeExecute | None = None,
    on_executed: Callable[[OrderOutcome], None] | None = None,
) -> Submission:
    """The second half of the flow: execute every proposed outcome in order,
    then write the RSA ledger for each placed buy.

    `stop_on_rejection` is the one policy the surfaces differ on: an
    execute-time rejection (expired or unknown proposal, dry-run mismatch)
    either stops the run there or is recorded and the next order executes.
    `before_execute` may return False to leave one order unsent: its proposal
    is withdrawn and the next order executes.
    `on_executed` is called right after each order executes, rejected or
    not, before the next one runs: anything that must not be lost if a later
    order raises (marking a signal executed) belongs there. Placed buys are
    written to the ledger once executing stops, under split terms read
    before the first order executed.
    """
    say = _best_effort(emit)
    terms = {
        o.index: ledger_terms(o.order, store_path)
        for o in outcomes
        if o.proposal is not None and o.order.action == "buy" and not dry_run
    }
    try:
        for outcome in outcomes:
            if outcome.proposal is None:
                continue
            proposal_id = str(outcome.proposal["proposal_id"])
            if before_execute is not None and before_execute(outcome) is False:
                engine.withdraw_proposal(proposal_id)
                continue
            say(
                f"executing proposal {proposal_id[:12]}… for {outcome.order.label} "
                f"({outcome.proposal.get('leg_count', 0)} leg(s))"
            )
            executed = await engine.execute_order(proposal_id=proposal_id, dry_run=dry_run)
            outcome.execution = executed
            _report_execution(executed, outcome.order.label, say)
            if on_executed is not None:
                on_executed(outcome)
            if outcome.rejected and stop_on_rejection:
                break
    finally:
        # After every order has executed, not between them: the ledger write
        # reads holdings (browser brokers included), and the proposals still
        # waiting to execute expire. `finally`, so a buy placed before a later
        # order raised is still recorded.
        for outcome in outcomes:
            if outcome.index in terms:
                await record_buy(engine, outcome, terms[outcome.index], store_path, say)

    return Submission(dry_run=dry_run, outcomes=outcomes)


async def submit_orders(
    orders: Sequence[Order],
    *,
    engine: Any,
    init_sessions: Callable[[list[str]], Awaitable[Any]],
    store_path: str,
    dry_run: bool,
    emit: Emit,
    stop_on_rejection: bool,
    before_execute: BeforeExecute | None = None,
    on_executed: Callable[[OrderOutcome], None] | None = None,
) -> Submission:
    """Run `orders` through the engine and return what became of each:
    `propose_orders`, then `execute_proposed`.

    Raises `OrderRefused` when the gate refuses any order at propose time,
    before anything executes.
    """
    outcomes = await propose_orders(
        orders, engine=engine, init_sessions=init_sessions, dry_run=dry_run, emit=emit
    )
    return await execute_proposed(
        outcomes,
        engine=engine,
        store_path=store_path,
        dry_run=dry_run,
        emit=emit,
        stop_on_rejection=stop_on_rejection,
        before_execute=before_execute,
        on_executed=on_executed,
    )


async def execute_stored_proposal(
    proposal_id: str,
    *,
    engine: Any,
    store_path: str,
    dry_run: bool,
    emit: Emit,
    split_ratio: str | None = None,
) -> ExecutionResult:
    """Execute a proposal minted earlier, possibly by another process (the
    agent CLI's two-step propose / execute), and write the RSA ledger for a
    placed buy as every other surface does.

    No `Order` survives between the two steps, so the order is read back
    from the execution itself, and its split terms (`split_ratio`, else a
    staged signal) are read once it has executed. Nothing in this path marks
    a signal, so reading them afterwards finds the same terms.
    """
    say = _best_effort(emit)
    say(f"executing proposal {proposal_id[:12]}…")
    executed = await engine.execute_order(proposal_id=proposal_id, dry_run=dry_run)
    _report_execution(executed, f"proposal {proposal_id[:12]}…", say)
    if executed.is_rejected or executed.side != "buy" or executed.dry_run:
        return executed

    assert executed.ticker is not None and executed.qty is not None  # set on every non-rejected result
    order = Order(
        action="buy",
        quantity=executed.qty,
        ticker=executed.ticker,
        price=None,
        brokers=tuple(dict.fromkeys(leg.broker for leg in executed.legs)),
        split_ratio=split_ratio,
    )
    outcome = OrderOutcome(
        index=0,
        order=order,
        validated=list(order.brokers),
        validation_skipped=[],
        execution=executed,
    )
    await record_buy(engine, outcome, ledger_terms(order, store_path), store_path, say)
    return executed
