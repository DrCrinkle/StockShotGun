"""Holdings view: one page per account, across every broker read."""

from typing import Any

from brokers.holdings import account_display, position_display


class HoldingsView:
    """Pages through `{broker: {account_id: [position, ...]}}` one account
    at a time. A broker that holds nothing still gets a page, so it is never
    missing from what the operator sees."""

    def __init__(self, holdings_by_broker: dict[str, Any]):
        self.pages: list[tuple[str, str | None, list[Any]]] = []
        for broker, holdings in holdings_by_broker.items():
            if not holdings:
                self.pages.append((broker, None, []))
                continue
            for account_id, positions in holdings.items():
                self.pages.append((broker, account_id, positions))
        self.current_index = 0

    def next_account(self):
        self.current_index = (self.current_index + 1) % len(self.pages)

    def prev_account(self):
        self.current_index = (self.current_index - 1) % len(self.pages)

    def get_current_holdings_text(self):
        broker, account_id, positions = self.pages[self.current_index]
        where = "no accounts" if account_id is None else f"Account {account_display(account_id)}"
        text = (
            f"{broker} Holdings - {where} "
            f"({self.current_index + 1}/{len(self.pages)}):\n\n"
        )
        if not positions:
            return text + "No positions\n"
        for position in positions:
            shown = position_display(position)
            text += (
                f"{shown.symbol}: {shown.quantity} shares\n"
                f"  Cost Basis: {shown.cost_basis}\n"
                f"  Current Value: {shown.current_value}\n\n"
            )
        return text
