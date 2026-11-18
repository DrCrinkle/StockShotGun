"""Holdings view for displaying broker account positions."""

from brokers.holdings import account_display, position_display


class HoldingsView:
    """View for navigating and displaying holdings across multiple accounts."""

    def __init__(self, holdings_data, broker_name):
        self.holdings_data = holdings_data
        self.broker_name = broker_name
        self.account_ids = list(holdings_data.keys())
        self.current_index = 0

    def get_current_account(self):
        return self.account_ids[self.current_index]

    def next_account(self):
        self.current_index = (self.current_index + 1) % len(self.account_ids)

    def prev_account(self):
        self.current_index = (self.current_index - 1) % len(self.account_ids)

    def get_current_holdings_text(self):
        account_id = self.get_current_account()
        positions = self.holdings_data[account_id]

        text = (
            f"{self.broker_name} Holdings - Account {account_display(account_id)} "
            f"({self.current_index + 1}/{len(self.account_ids)}):\n\n"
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
