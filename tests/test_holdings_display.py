"""One reading of a position for display, shared by `holdings` and the TUI.

The two used to split Webull's `profile:account` key themselves and disagree
on value: the CLI fell back to `price * quantity`, the TUI showed N/A.
"""

from __future__ import annotations

from brokers.holdings import account_display, position_display
from cli.holdings import print_holdings
from tui.holdings_view import HoldingsView

PRICE_ONLY = {"symbol": "KAPA", "quantity": "3", "price": 1.5, "cost_basis": 2}


def test_an_account_key_shows_its_webull_profile():
    assert account_display("main:ACCT1") == "ACCT1 (Profile: main)"
    assert account_display("ACCT1") == "ACCT1"
    assert account_display(1234) == "1234"


def test_a_price_only_position_is_valued_at_price_times_quantity():
    shown = position_display(PRICE_ONLY)
    assert (shown.symbol, shown.quantity, shown.cost_basis, shown.current_value) == (
        "KAPA", "3", "$2.00", "$4.50",
    )


def test_current_value_wins_and_unknown_reads_na():
    assert position_display({"symbol": "X", "quantity": 1, "price": 9, "current_value": 2}).current_value == "$2.00"
    assert position_display({"symbol": "X", "quantity": 1}).current_value == "N/A"
    assert position_display({"quantity": 1}).symbol == "N/A"


def test_cli_and_tui_show_the_same_account_and_value(capsys):
    holdings = {"main:ACCT1": [PRICE_ONLY]}

    print_holdings(holdings)
    cli_text = capsys.readouterr().out
    tui_text = HoldingsView({"Webull": holdings}).get_current_holdings_text()

    for text in (cli_text, tui_text):
        assert "ACCT1 (Profile: main)" in text
        assert "$4.50" in text


def test_tui_pages_through_every_broker_and_account():
    view = HoldingsView(
        {
            "Webull": {"A1": [PRICE_ONLY], "A2": []},
            "Public": {},
        }
    )
    pages = []
    for _ in range(3):
        pages.append(view.get_current_holdings_text().splitlines()[0])
        view.next_account()

    assert pages == [
        "Webull Holdings - Account A1 (1/3):",
        "Webull Holdings - Account A2 (2/3):",
        "Public Holdings - no accounts (3/3):",
    ]
