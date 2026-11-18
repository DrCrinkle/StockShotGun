"""Each broker's state in the TUI's status line, read from what the orders did.

Kept apart from urwid so it can be tested without a screen.
"""

from collections.abc import Iterable

from cli.submission import OrderOutcome

QUEUED = "queued"
PLACED = "placed"
SKIPPED = "skipped"
FAILED = "failed"

# Display order, and which state wins when a broker is in several orders: a
# failure anywhere is what the operator must see first.
STATES = (FAILED, SKIPPED, PLACED, QUEUED)
_RANK = {state: rank for rank, state in enumerate(reversed(STATES))}


def broker_states(
    selected: Iterable[str], outcomes: Iterable[OrderOutcome]
) -> dict[str, str]:
    """`selected` start queued; each outcome moves its brokers on.

    A leg is judged by its bare `broker`, never its rendered `Broker:acct`
    label. A rejected order failed at every broker it was proposed to.
    """
    states = {broker: QUEUED for broker in selected}

    def move(broker: str, state: str) -> None:
        if _RANK[state] >= _RANK[states.get(broker, QUEUED)]:
            states[broker] = state

    for outcome in outcomes:
        for skip in outcome.validation_skipped + outcome.discovery_skipped:
            move(skip.broker, SKIPPED)
        if outcome.rejected:
            for broker in outcome.validated:
                move(broker, FAILED)
            continue
        for leg in outcome.legs:
            move(str(leg.get("broker")), PLACED if leg.get("ok") else FAILED)
    return states
