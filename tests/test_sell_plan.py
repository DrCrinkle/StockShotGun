"""`plan_sell` cases the engine tests do not reach through a real broker."""

from __future__ import annotations

from execution.sell_plan import (
    BLIND_POSITION_ON_SCOPED_BROKER,
    TEMPORARY_SYMBOL,
    SweptPosition,
    plan_sell,
)


def _arrived(broker: str, account: str, qty: float, symbol: str = "T") -> SweptPosition:
    return SweptPosition(broker, account, symbol, arrived=True, observed_qty=qty)


def test_scoped_broker_sells_each_account_and_refuses_a_blind_position():
    plan = plan_sell(
        "T",
        [_arrived("S", "a1", 2.0), _arrived("S", "a2", 3.0), _arrived("S", "primary", 5.0)],
        {"S": {"a1": 2.0, "a2": 3.0}},
        account_scoped=lambda broker: True,
    )
    assert plan.groups == {2.0: {"S": ["a1"]}, 3.0: {"S": ["a2"]}}
    assert [(r.position.account_id, r.reason) for r in plan.refused] == [
        ("primary", BLIND_POSITION_ON_SCOPED_BROKER)
    ]


def test_blind_broker_with_a_share_under_the_temporary_symbol_sells_nothing():
    # The D-symbol share is reported; the other account cannot be sold alone
    # because a blind sell also reaches the account holding the D share.
    plan = plan_sell(
        "T",
        [_arrived("B", "a1", 1.0), _arrived("B", "a2", 1.0, symbol="TD")],
        {"B": {"a1": 1.0}},
        account_scoped=lambda broker: False,
    )
    assert plan.groups == {}
    assert [r.reason for r in plan.refused] == [
        TEMPORARY_SYMBOL,
        "blind_broker_positions_not_all_arrived",
    ]
