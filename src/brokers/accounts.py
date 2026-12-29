"""Which account an order leg or ledger position targets.

A broker whose trade function cannot target one account (it fans an order
out across every account on the login itself) is dispatched one "blind" leg,
recorded under BLIND_ACCOUNT_ID.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ConfirmedFills:
    """Broker evidence returned with placement. Each tuple is ID, shares, price."""

    fills: tuple[tuple[str, float, float], ...]
    order_id: int | None = None
    terminal: bool = False
    incomplete: bool = False


BLIND_ACCOUNT_ID = "primary"


def is_blind(account_id: str | None) -> bool:
    """True for the blind placeholder (and for no account id at all)."""
    return (account_id or "").strip().lower() in ("", BLIND_ACCOUNT_ID)
