"""Quantity rendering. OrderIntent.qty is a float so fractional-share brokers
work, which means a single whole share reaches a broker as 1.0. Wells Fargo
typed that straight into its OrderQuantity form field as "1.0"."""

import pytest

from brokers.base import format_qty, normalize_qty


@pytest.mark.parametrize(
    "value,expected",
    [(1.0, 1), (1, 1), (10.0, 10), (0.0, 0), (-3.0, -3)],
)
def test_whole_share_quantities_normalize_to_int(value, expected):
    got = normalize_qty(value)
    assert got == expected
    assert isinstance(got, int)


@pytest.mark.parametrize("value", [0.5, 2.75, 0.001])
def test_fractional_quantities_keep_their_value(value):
    got = normalize_qty(value)
    assert got == value
    assert isinstance(got, float)


@pytest.mark.parametrize(
    "value,expected",
    [(1.0, "1"), (1, "1"), (10.0, "10"), (0.5, "0.5"), (2.75, "2.75")],
)
def test_format_qty_drops_the_trailing_zero(value, expected):
    assert format_qty(value) == expected


@pytest.mark.parametrize("value", ["abc", None])
def test_non_numeric_values_pass_through_unchanged(value):
    # Defensive: never raise inside an order-placement path.
    assert normalize_qty(value) == value
    assert format_qty(value) == str(value)
