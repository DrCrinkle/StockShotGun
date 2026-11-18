"""Reading broker holdings: {account_id: [{"symbol", "quantity", ...}]}."""

from brokers import holdings


def _held(**accounts):
    return {acct: [{"symbol": sym, "quantity": qty} for sym, qty in pos] for acct, pos in accounts.items()}


def test_every_account_holding_the_ticker_is_reported():
    h = _held(a1=[("KAPA", 1)], a2=[("KAPA", 1), ("VTI", 9)], a3=[("VTI", 2)])
    assert holdings.quantity_by_account(h, "kapa") == {"a1": 1.0, "a2": 1.0}
    assert holdings.total_quantity(h, "KAPA") == 2.0


def test_numeric_strings_count():
    # Tradier passes quantities through as strings.
    assert holdings.total_quantity({"a": [{"symbol": "KAPA", "quantity": "3"}]}, "KAPA") == 3.0


def test_nothing_held_reads_the_same_in_every_encoding():
    for empty in (None, {}, {"a": []}):
        assert holdings.quantity_by_account(empty, "KAPA") == {}
        assert holdings.total_quantity(empty) == 0.0


def test_unreadable_entries_are_skipped():
    assert holdings.quantity_by_account({"_error": "boom", "a": ["x", {"symbol": "KAPA"}]}, "KAPA") == {}
