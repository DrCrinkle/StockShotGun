"""The TUI's broker status line comes from what each order actually did.

It used to set every broker to "queued" on submit and leave it there: the
"authing"/"timed-out" states it waited on were never set by anything.
"""

from __future__ import annotations

from cli.submission import Order, OrderOutcome, Skip
from tui.broker_status import FAILED, PLACED, QUEUED, SKIPPED, broker_states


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
        outcome.execution = {"results": [], "rejected": True, "reason": "breaker_open"}
    elif legs is not None:
        outcome.execution = {
            "results": [
                {"broker": b, "account_id": a, "ok": ok} for b, a, ok in legs
            ]
        }
    return outcome


def test_selected_brokers_start_queued():
    assert broker_states(["Public", "Fennel"], []) == {"Public": QUEUED, "Fennel": QUEUED}


def test_each_broker_takes_the_outcome_of_its_legs():
    outcome = _outcome(
        ["Public", "Robinhood", "Fennel", "SoFi"],
        legs=[("Public", "primary", True), ("Robinhood", "primary", False)],
        validation=[("Fennel", "no shares")],
        discovery=[("SoFi", "no real account ids")],
    )
    states = broker_states(["Public", "Robinhood", "Fennel", "SoFi"], [outcome])

    assert states == {"Public": PLACED, "Robinhood": FAILED, "Fennel": SKIPPED, "SoFi": SKIPPED}


def test_multi_account_legs_are_read_by_bare_broker_name():
    outcome = _outcome(["Fennel"], legs=[("Fennel", "acct-1", True), ("Fennel", "acct-2", True)])
    assert broker_states(["Fennel"], [outcome]) == {"Fennel": PLACED}


def test_a_rejected_order_failed_at_every_broker_it_was_proposed_to():
    outcome = _outcome(["Public", "Fennel"], rejected=True)
    assert broker_states(["Public", "Fennel"], [outcome]) == {"Public": FAILED, "Fennel": FAILED}


def test_a_failure_in_any_order_outranks_a_placement_in_another():
    placed = _outcome(["Public"], legs=[("Public", "primary", True)], index=0)
    failed = _outcome(["Public"], legs=[("Public", "primary", False)], index=1)

    assert broker_states(["Public"], [failed, placed]) == {"Public": FAILED}
    assert broker_states(["Public"], [placed, failed]) == {"Public": FAILED}


def test_an_order_not_yet_executed_leaves_its_brokers_queued():
    assert broker_states(["Public"], [_outcome(["Public"])]) == {"Public": QUEUED}
