"""MM/DD dates: the one reading of a year-less date and the one rule for
which year it falls in.

Chat recaps write split dates as MM/DD, and `buy_signals.target_date` stores
them that way, so every consumer has to pick a year. The rule is always the
same: the first date with that month and day on or after some start date.
Callers differ only in the start they pass.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

_MMDD = re.compile(r"(\d{1,2})/(\d{1,2})")
_CANONICAL_MMDD = re.compile(r"\d{2}/\d{2}")

# How far back a year-less split date may lie and still mean this year: a
# signal whose date passed a few months ago is late, not next year's.
SPLIT_DATE_LOOKBACK = timedelta(days=180)


def parse_mmdd(text: str) -> tuple[int, int]:
    """Month and day of an MM/DD; `ValueError` unless it names a calendar day
    (02/29 counts: some year has one)."""
    match = _MMDD.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"{text!r} is not an MM/DD date")
    month, day = int(match.group(1)), int(match.group(2))
    date(2000, month, day)  # a leap year, so this rejects only impossible days
    return month, day


def is_mmdd(text: str) -> bool:
    """Written as a stored MM/DD: two digits, a slash, two digits (the form
    `to_mmdd` writes). Not a calendar check; `parse_mmdd` is."""
    return _CANONICAL_MMDD.fullmatch(text) is not None


def to_mmdd(day: date) -> str:
    """A date as the year-less MM/DD that `buy_signals.target_date` stores."""
    return day.strftime("%m/%d")


def next_on_or_after(month: int, day: int, start: date) -> date:
    """The first date with this month and day on or after `start`. 02/29
    waits for the next leap year."""
    date(2000, month, day)
    year = start.year
    while True:
        try:
            candidate = date(year, month, day)
        except ValueError:
            year += 1
            continue
        if candidate >= start:
            return candidate
        year += 1


def in_year(text: str, year: int) -> date:
    """An MM/DD in a named year; `ValueError` when that year lacks the day."""
    month, day = parse_mmdd(text)
    return date(year, month, day)


def split_date_iso(value: str | None, today: date) -> str | None:
    """A signal's split date as ISO YYYY-MM-DD, or None when there is none.

    ISO passes through (`calendar_signals.effective_date` is ISO); MM/DD
    resolves to its first occurrence no more than `SPLIT_DATE_LOOKBACK`
    before `today`, so a January date read in August means next January.
    """
    if value is None or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        pass
    try:
        month, day = parse_mmdd(value)
    except ValueError:
        return None
    return next_on_or_after(month, day, today - SPLIT_DATE_LOOKBACK).isoformat()
