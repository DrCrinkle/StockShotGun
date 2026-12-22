"""Which sell legs a set of swept positions can safely become.

An account-scoped broker sells each arrived position in its own account. A
blind broker cannot: its trade fn places the same order in EVERY account on
the login. One blind sell of `qty` is therefore right only when every account
holding the ticker holds exactly `qty`, and every position the ledger has at
that broker has arrived. Anything else is refused with a reason, never
guessed: N legs, or one leg of the wrong size, would sell shares the play
never bought.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from brokers.accounts import BLIND_ACCOUNT_ID, is_blind

TEMPORARY_SYMBOL = "held_under_temporary_symbol"
BLIND_NOT_ALL_ARRIVED = "blind_broker_positions_not_all_arrived"
BLIND_UNEQUAL_QUANTITIES = "blind_broker_accounts_hold_different_quantities"
BLIND_POSITION_ON_SCOPED_BROKER = "blind_position_at_account_scoped_broker"


@dataclass(frozen=True)
class SweptPosition:
    """One ledger position as the sweep classified it."""

    broker: str
    account_id: str
    symbol: str  # where the shares were seen: the ticker or `{ticker}D`
    arrived: bool
    observed_qty: float | None


@dataclass(frozen=True)
class Refusal:
    position: SweptPosition
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "broker": self.position.broker,
            "account_id": self.position.account_id,
            "symbol": self.position.symbol,
            "observed_qty": self.position.observed_qty,
            "reason": self.reason,
        }


@dataclass
class SellPlan:
    # qty -> broker -> account ids (the blind placeholder for a blind broker).
    # One OrderIntent carries one qty, so each qty is its own proposal.
    groups: dict[float, dict[str, list[str]]] = field(default_factory=dict)
    refused: list[Refusal] = field(default_factory=list)

    def _add(self, qty: float, broker: str, account_id: str) -> None:
        self.groups.setdefault(qty, {}).setdefault(broker, []).append(account_id)


def blind_sell_quantity(held: Mapping[str, float]) -> float | None:
    """One order is repeated per account. Never broadcast an aggregate."""
    quantities = set(held.values())
    if len(quantities) != 1:
        return None
    qty = quantities.pop()
    return qty if qty > 0 else None


def scoped_sell_legs(held: Mapping[str, float]) -> dict[float, list[str]]:
    """The sell legs at an account-scoped broker: each account sells what it
    holds, in its own account. Accounts holding the same quantity share one
    entry, because one proposal carries one quantity. An account holding
    nothing gets no leg.

    The one place holdings become per-account sell legs: `plan_sell` uses it
    for `sell_arrived`, and `automate` for its sell triggers.
    """
    legs: dict[float, list[str]] = {}
    for account_id, qty in held.items():
        if qty > 0:
            legs.setdefault(qty, []).append(account_id)
    return legs


def plan_sell(
    ticker: str,
    positions: Sequence[SweptPosition],
    held_by_broker: Mapping[str, Mapping[str, float]],
    account_scoped: Callable[[str], bool],
) -> SellPlan:
    """The sell legs for `positions` (one trade's, every status).

    `held_by_broker` is what each broker's holdings read showed of `ticker`,
    per account, including empty destinations. `account_scoped(broker)` says
    whether the broker can place on one named account.
    """
    plan = SellPlan()
    by_broker: dict[str, list[SweptPosition]] = {}
    for position in positions:
        by_broker.setdefault(position.broker, []).append(position)

    for broker, at_broker in by_broker.items():
        arrived = [p for p in at_broker if p.arrived]
        if not arrived:
            continue
        # A sell under the temporary symbol would slip past a freeze on the
        # ticker, so it is reported for the operator, never proposed.
        plan.refused.extend(
            Refusal(p, TEMPORARY_SYMBOL) for p in arrived if p.symbol != ticker
        )
        sellable = [p for p in arrived if p.symbol == ticker]
        if not sellable:
            continue

        if account_scoped(broker):
            held: dict[str, float] = {}
            for p in sellable:
                if is_blind(p.account_id):
                    # Its quantity is every account's, and no account is named.
                    plan.refused.append(Refusal(p, BLIND_POSITION_ON_SCOPED_BROKER))
                else:
                    held[p.account_id] = float(p.observed_qty or 0)
            for qty, account_ids in scoped_sell_legs(held).items():
                for account_id in account_ids:
                    plan._add(qty, broker, account_id)
            continue

        if len(sellable) != len(at_broker):
            plan.refused.extend(Refusal(p, BLIND_NOT_ALL_ARRIVED) for p in sellable)
            continue
        common_qty = blind_sell_quantity(held_by_broker.get(broker, {}))
        if common_qty is None:
            plan.refused.extend(Refusal(p, BLIND_UNEQUAL_QUANTITIES) for p in sellable)
            continue
        plan._add(common_qty, broker, BLIND_ACCOUNT_ID)
    return plan
