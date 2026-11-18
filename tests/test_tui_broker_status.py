"""The TUI's broker status line comes from what each order actually did.

It used to set every broker to "queued" on submit and leave it there: the
"authing"/"timed-out" states it waited on were never set by anything.
"""

from __future__ import annotations

from execution.ports import ExecutionResult, PlaceResult
from orders.submission import Order, OrderOutcome, Skip
from tui.broker_status import FAILED, PLACED, QUEUED, SKIPPED, advance, queued, settle


def _outcome(brokers, *, legs=None, rejected=False, validation=(), discovery=(), index=0):
    order = Order(action="buy", quantity=1, ticker="TSLA", price=None, brokers=tuple(brokers))
    skipped = {s for s, _ in validation}
    outcome = OrderOutcome(
        index=index,
        order=order,
        validated=[b for b in brokers if b not in skipped],
        validation_skipped=[Skip(b, r) for b, r in validation],
        discovery_skipped=[Skip(b, r) for b, r in discovery],
    )
    if rejected:
        outcome.execution = ExecutionResult.rejected("p", False, "breaker_open", "circuit open")
    elif legs is not None:
        outcome.execution = ExecutionResult(
            proposal_id="p",
            dry_run=False,
            legs=tuple(
                PlaceResult(broker=b, account_id=a, ok=ok, dry_run=False, idempotency_key="k")
                for b, a, ok in legs
            ),
        )
    return outcome


def test_a_submission_starts_with_every_broker_queued():
    assert queued(["Public", "Fennel", "Public"]) == {"Public": QUEUED, "Fennel": QUEUED}


def test_each_broker_takes_the_outcome_of_its_legs():
    brokers = ["Public", "Robinhood", "Fennel", "SoFi"]
    outcome = _outcome(
        brokers,
        legs=[("Public", "primary", True), ("Robinhood", "primary", False)],
        validation=[("Fennel", "no shares")],
        discovery=[("SoFi", "no real account ids")],
    )

    assert advance(queued(brokers), [outcome]) == {
        "Public": PLACED, "Robinhood": FAILED, "Fennel": SKIPPED, "SoFi": SKIPPED,
    }


def test_orders_fed_one_at_a_time_never_send_a_broker_back_to_queued():
    """The TUI advances the line as each order executes."""
    first = _outcome(["Public"], legs=[("Public", "primary", True)], index=0)
    second = _outcome(["Fennel"], legs=[("Fennel", "primary", True)], index=1)

    states = advance(queued(["Public", "Fennel"]), [first])
    assert states == {"Public": PLACED, "Fennel": QUEUED}
    states = advance(states, [second])
    assert states == {"Public": PLACED, "Fennel": PLACED}


def test_account_scoped_legs_are_read_by_bare_broker_name():
    outcome = _outcome(["Fennel"], legs=[("Fennel", "acct-1", True), ("Fennel", "acct-2", True)])
    assert advance(queued(["Fennel"]), [outcome]) == {"Fennel": PLACED}


def test_a_rejected_order_failed_at_every_broker_it_was_proposed_to():
    outcome = _outcome(["Public", "Fennel"], rejected=True)
    assert advance(queued(["Public", "Fennel"]), [outcome]) == {"Public": FAILED, "Fennel": FAILED}


def test_a_failure_in_any_order_outranks_a_placement_in_another():
    placed = _outcome(["Public"], legs=[("Public", "primary", True)], index=0)
    failed = _outcome(["Public"], legs=[("Public", "primary", False)], index=1)

    assert advance(queued(["Public"]), [failed, placed]) == {"Public": FAILED}
    assert advance(queued(["Public"]), [placed, failed]) == {"Public": FAILED}


def test_settling_a_stopped_run_marks_what_never_executed_as_failed():
    states = {"Public": PLACED, "Fennel": QUEUED, "SoFi": SKIPPED}
    assert settle(states) == {"Public": PLACED, "Fennel": FAILED, "SoFi": SKIPPED}
