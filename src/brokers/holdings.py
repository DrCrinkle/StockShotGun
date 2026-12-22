"""Reading a broker's holdings: the one place their shape is interpreted.

Every broker `GetHoldings` returns ``{account_id: [position, ...]}`` where a
position is a dict with ``"symbol"`` and ``"quantity"`` (a number, or a
numeric string as some APIs send it), plus optional ``cost_basis``,
``current_value`` and ``price``. Nothing held may come back as ``None``, ``{}``
or empty lists; all three read as no positions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

Position = dict[str, Any]


def positions(holdings: Any) -> Iterator[tuple[str, Position]]:
    """Every (account_id, position) pair; anything not in the shape is skipped."""
    if not isinstance(holdings, dict):
        return
    for account_id, account_positions in holdings.items():
        if not isinstance(account_positions, list):
            continue
        for position in account_positions:
            if isinstance(position, dict):
                yield str(account_id), position


def quantity(position: Position) -> float:
    try:
        return float(position.get("quantity") or 0)
    except (TypeError, ValueError):
        return 0.0


def quantity_by_account(holdings: Any, ticker: str, *, include_empty: bool = False) -> dict[str, float]:
    """Keep zeroes when planning sales that would hit every account."""
    key = ticker.upper()
    found: dict[str, float] = {}
    for account_id, position in positions(holdings):
        symbol = position.get("symbol")
        if isinstance(symbol, str) and symbol.upper() == key:
            found[account_id] = found.get(account_id, 0.0) + quantity(position)
    if include_empty and isinstance(holdings, dict):
        return {str(a): found.get(str(a), 0.0) for a in holdings}
    return {account: qty for account, qty in found.items() if qty}


def total_quantity(holdings: Any, ticker: str | None = None) -> float:
    """Shares across every account: of `ticker`, or of everything listed."""
    if ticker is not None:
        return sum(quantity_by_account(holdings, ticker).values())
    return sum(quantity(position) for _, position in positions(holdings))


# --- display -----------------------------------------------------------------


def account_display(account_key: Any) -> str:
    """An account key as the operator reads it. Webull keys an account
    `profile:account_id` when it has several logins; that shows as
    `account_id (Profile: profile)`. Any other key shows as it is."""
    profile, colon, account_id = str(account_key).partition(":")
    if not colon:
        return profile  # no profile prefix: the whole key is the account
    return f"{account_id} (Profile: {profile})" if profile else account_id


@dataclass(frozen=True)
class PositionDisplay:
    """One position's fields as text: dollars as `$1.23`, unknown as `N/A`."""

    symbol: str
    quantity: str
    cost_basis: str
    current_value: str


def _dollars(value: Any) -> str:
    try:
        return f"${float(value):.2f}"
    except (TypeError, ValueError):
        return "N/A"


def position_display(position: Position) -> PositionDisplay:
    """A position for display. Its value is `current_value`, else
    `price` x `quantity` for a broker that reports only a price."""
    value = position.get("current_value")
    if value is None and position.get("price") is not None:
        try:
            value = float(position["price"]) * quantity(position)
        except (TypeError, ValueError):
            value = None
    return PositionDisplay(
        symbol=str(position.get("symbol") or "N/A"),
        quantity=str(position.get("quantity", 0)),
        cost_basis=_dollars(position.get("cost_basis")),
        current_value=_dollars(value),
    )
