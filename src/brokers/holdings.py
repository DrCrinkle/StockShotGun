"""Reading a broker's holdings: the one place their shape is interpreted.

Every broker `GetHoldings` returns ``{account_id: [position, ...]}`` where a
position is a dict with ``"symbol"`` and ``"quantity"`` (a number, or a
numeric string as some APIs send it), plus optional ``cost_basis``,
``current_value`` and ``price``. Nothing held may come back as ``None``, ``{}``
or empty lists; all three read as no positions.
"""

from __future__ import annotations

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


def quantity_by_account(holdings: Any, ticker: str) -> dict[str, float]:
    """Shares of `ticker` per account, for accounts that hold any."""
    key = ticker.upper()
    found: dict[str, float] = {}
    for account_id, position in positions(holdings):
        symbol = position.get("symbol")
        if isinstance(symbol, str) and symbol.upper() == key:
            found[account_id] = found.get(account_id, 0.0) + quantity(position)
    return {account: qty for account, qty in found.items() if qty}


def total_quantity(holdings: Any, ticker: str | None = None) -> float:
    """Shares across every account: of `ticker`, or of everything listed."""
    if ticker is not None:
        return sum(quantity_by_account(holdings, ticker).values())
    return sum(quantity(position) for _, position in positions(holdings))
