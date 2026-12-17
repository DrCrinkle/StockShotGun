"""The regular US equity session, read from UTC instants so the New York
conversion (EST and EDT) is part of every case."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

import market_hours


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "utc, regular",
    [
        # January (EST, UTC-5): 09:30 ET is 14:30Z, 16:00 ET is 21:00Z.
        ("2026-01-14T14:29:59", False),
        ("2026-01-14T14:30:00", True),
        ("2026-01-14T20:59:59", True),
        ("2026-01-14T21:00:00", False),
        # July (EDT, UTC-4): 09:30 ET is 13:30Z, 16:00 ET is 20:00Z.
        ("2026-07-15T13:29:59", False),
        ("2026-07-15T13:30:00", True),
        ("2026-07-15T19:59:59", True),
        ("2026-07-15T20:00:00", False),
        # Weekend, mid-day.
        ("2026-12-19T17:00:00", False),
        # Independence Day on a Saturday is observed on Friday 07-03.
        ("2026-07-03T17:00:00", False),
        # Good Friday 2026 is 04-03.
        ("2026-04-03T17:00:00", False),
        # Christmas Eve 2026 (Thursday) closes at 13:00 ET (18:00Z).
        ("2026-12-24T17:59:59", True),
        ("2026-12-24T18:00:00", False),
        # The day after Thanksgiving 2026 (11-27) closes at 13:00 ET.
        ("2026-11-27T18:30:00", False),
        # 2026-07-02 is a full day: the 07-03 holiday leaves no early close.
        ("2026-07-02T19:30:00", True),
        # 2028-07-03 (Monday) closes at 13:00 ET (17:00Z).
        ("2028-07-03T16:59:59", True),
        ("2028-07-03T17:00:00", False),
    ],
)
def test_regular_session(utc, regular):
    assert market_hours.is_regular_session(_utc(utc)) is regular


@pytest.mark.parametrize(
    "day, trading",
    [
        (date(2026, 1, 1), False),  # New Year's Day
        (date(2026, 1, 19), False),  # MLK Day
        (date(2026, 2, 16), False),  # Washington's Birthday
        (date(2026, 5, 25), False),  # Memorial Day
        (date(2026, 6, 19), False),  # Juneteenth
        (date(2026, 9, 7), False),  # Labor Day
        (date(2026, 11, 26), False),  # Thanksgiving
        (date(2026, 12, 25), False),  # Christmas
        (date(2027, 12, 31), True),  # Saturday New Year's Day is not observed on Friday
        (date(2027, 6, 18), False),  # Saturday Juneteenth observed Friday
        (date(2028, 12, 25), False),  # Christmas on a Monday
        (date(2026, 12, 17), True),
    ],
)
def test_trading_days(day, trading):
    assert market_hours.is_trading_day(day) is trading
