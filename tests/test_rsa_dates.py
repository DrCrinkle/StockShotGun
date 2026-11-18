"""Year-less MM/DD dates (`rsa_domain.dates`): one parser, one rule for the
year, used by the ledger's split date, the due-buy queue and `--today-mmdd`."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from rsa_domain.dates import (
    in_year,
    is_mmdd,
    next_on_or_after,
    parse_mmdd,
    split_date_iso,
    to_mmdd,
)
from rsa_domain.recap import AutomationRecapStore

AUG_28 = date(2026, 8, 28)


@pytest.mark.parametrize(
    "text,expected",
    [("08/28", True), ("12/31", True), ("8/5", False), ("2026-08-28", False), ("08/28 ", False)],
)
def test_is_mmdd_accepts_only_the_stored_two_digit_form(text, expected):
    assert is_mmdd(text) is expected


def test_to_mmdd_writes_what_is_mmdd_reads():
    assert to_mmdd(date(2026, 1, 5)) == "01/05"
    assert is_mmdd(to_mmdd(date(2026, 1, 5)))


@pytest.mark.parametrize(
    "value,expected",
    [
        ("08/28", "2026-08-28"),
        ("08/31", "2026-08-31"),
        ("12/31", "2026-12-31"),
        ("8/5", "2026-08-05"),  # unpadded; 23 days back is still this year
        ("2026-09-01", "2026-09-01"),  # calendar_signals is already ISO
    ],
)
def test_signal_dates_normalise_to_iso(value, expected):
    # buy_signals.target_date is MM/DD but record_rsa_trade validates ISO and
    # rejects anything else, failing the whole ledger write (2026-08-28).
    assert split_date_iso(value, AUG_28) == expected


def test_a_stale_month_rolls_to_next_year():
    # January resolved in August means next January, not eight months ago.
    assert split_date_iso("01/05", AUG_28) == "2027-01-05"


def test_a_recent_past_date_stays_this_year():
    assert split_date_iso("06/01", AUG_28) == "2026-06-01"


@pytest.mark.parametrize("value", [None, "", "garbage", "13/40", "2/30/2026", "02/30"])
def test_unparseable_dates_return_none_rather_than_raising(value):
    # expected_split_date is optional; a bad date must not lose the trade.
    assert split_date_iso(value, AUG_28) is None


@pytest.mark.parametrize("value", ["13/01", "02/30", "1-5", "", "01/05/2026"])
def test_parse_mmdd_rejects_what_is_not_a_calendar_day(value):
    with pytest.raises(ValueError):
        parse_mmdd(value)


def test_parse_mmdd_reads_padded_and_unpadded():
    assert parse_mmdd("08/05") == (8, 5)
    assert parse_mmdd("8/5") == (8, 5)
    assert parse_mmdd("02/29") == (2, 29)


def test_next_on_or_after_includes_the_start_day():
    assert next_on_or_after(8, 28, AUG_28) == AUG_28
    assert next_on_or_after(8, 27, AUG_28) == date(2027, 8, 27)


def test_february_29_waits_for_a_leap_year():
    assert next_on_or_after(2, 29, AUG_28) == date(2028, 2, 29)


def test_in_year_refuses_a_day_the_year_lacks():
    assert in_year("03/01", 2026) == date(2026, 3, 1)
    with pytest.raises(ValueError):
        in_year("02/29", 2026)


# --------------------------------------------------------- the due-buy queue
def _buy(store: AutomationRecapStore, ticker: str, target: str | None, created: datetime) -> None:
    store.conn.execute(
        "INSERT INTO buy_signals(ticker, target_date, ratio, round_num, notes,"
        " signal_key, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (ticker, target, "1:10", None, "", f"k-{ticker}", "pending", created.isoformat()),
    )
    store.conn.commit()


def test_due_buys_follow_the_date_rule(tmp_path):
    store = AutomationRecapStore(str(tmp_path / "db.sqlite3"))
    _buy(store, "UNDATED", None, datetime(2026, 8, 1))
    _buy(store, "TODAY", "08/28", datetime(2026, 8, 1))
    _buy(store, "LATER", "09/02", datetime(2026, 8, 1))
    # Recorded in December for a January date: due next January, not last.
    _buy(store, "NEWYEAR", "01/05", datetime(2025, 12, 20))
    _buy(store, "BADDATE", "13/40", datetime(2026, 8, 1))

    due = {row["ticker"] for row in store.get_due_buy_signals(AUG_28)}
    store.close()

    assert due == {"UNDATED", "TODAY", "NEWYEAR"}
