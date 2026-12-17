"""US equity regular-session hours: 09:30-16:00 America/New_York on NYSE
trading days, 09:30-13:00 on the scheduled early-close days.

The holiday rules are NYSE's standing ones (weekend holidays observed on the
nearest weekday, except that a Saturday New Year's Day is not observed on the
Friday before) plus Good Friday. Unscheduled closures (a national day of
mourning, an exchange outage) are not known here.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
OPEN = time(9, 30)
CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The nth (1-based) `weekday` (Monday=0) of a month."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    following = date(year + (month == 12), month % 12 + 1, 1)
    last = following - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (the anonymous Gregorian algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def holidays(year: int) -> set[date]:
    """NYSE full-day closures falling in `year`."""
    days = {
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        _easter(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),
    }
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year's Day is not observed
        days.add(_observed(new_year))
    return days


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in holidays(day.year)


def close_time(day: date) -> time:
    """The regular session's close on a trading day: 13:00 on the day before
    Independence Day, the day after Thanksgiving and Christmas Eve (when each
    is itself a trading day), otherwise 16:00."""
    early = {
        date(day.year, 7, 3),
        _nth_weekday(day.year, 11, 3, 4) + timedelta(days=1),
        date(day.year, 12, 24),
    }
    return EARLY_CLOSE if day in early else CLOSE


def is_regular_session(moment: datetime) -> bool:
    """Whether `moment` (timezone-aware) falls in the regular session."""
    local = moment.astimezone(EASTERN)
    day = local.date()
    return is_trading_day(day) and OPEN <= local.time() < close_time(day)
