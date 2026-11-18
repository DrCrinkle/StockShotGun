"""Each broker's state in the TUI's status line, read from what the orders did.

Kept apart from urwid so it can be tested without a screen.
"""

from collections.abc import Iterable, Mapping

from orders.submission import OrderOutcome

QUEUED = "queued"
PLACED = "placed"
SKIPPED = "skipped"
FAILED = "failed"

# Display order, and which state wins when a broker is in several orders: a
# failure anywhere is what the operator must see first.
STATES = (FAILED, SKIPPED, PLACED, QUEUED)
_RANK = {state: rank for rank, state in enumerate(reversed(STATES))}


def queued(brokers: Iterable[str]) -> dict[str, str]:
    """The line when a submission starts: every broker it names, queued."""
    return {broker: QUEUED for broker in brokers}


def advance(states: Mapping[str, str], outcomes: Iterable[OrderOutcome]) -> dict[str, str]:
    """`states` moved on by `outcomes`; a state only ever moves toward FAILED,
    so feeding orders one at a time never sends a broker back to queued.

    A leg is judged by its bare `broker`, never its rendered `Broker:acct`
    label. A rejected order failed at every broker it was proposed to.
    """
    moved = dict(states)

    def move(broker: str, state: str) -> None:
        if _RANK[state] >= _RANK[moved.get(broker, QUEUED)]:
            moved[broker] = state

    for outcome in outcomes:
        for skip in outcome.validation_skipped + outcome.discovery_skipped:
            move(skip.broker, SKIPPED)
        if outcome.rejected:
            for broker in outcome.validated:
                move(broker, FAILED)
            continue
        for leg in outcome.legs:
            move(str(leg.get("broker")), PLACED if leg.get("ok") else FAILED)
    return moved


def settle(states: Mapping[str, str]) -> dict[str, str]:
    """The line once a submission has stopped: a broker still queued was never
    placed (the run was refused or broke off before its order executed)."""
    return {broker: FAILED if state == QUEUED else state for broker, state in states.items()}
