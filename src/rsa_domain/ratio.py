"""Split ratios: the one reading of an `N:D` ratio, wherever it was written.

A ratio is `new:old` — 1:25 means one share for every twenty-five held. Terms
may be decimals because FINRA publishes them ("1:2.5" for VRHI, 2026-09-01);
they are reduced to lowest whole terms, so 1:2.5 reads as 2:5. Whitespace
around the colon is allowed because the Nasdaq calendar writes "1 : 20".
The colon is the only separator: a slash would read a date in a recap note
("10/15") as a ratio.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from fractions import Fraction

_TERM = r"\d+(?:\.\d+)?"
_RATIO = rf"({_TERM})\s*:\s*({_TERM})"
_WHOLE = re.compile(_RATIO)
_INSIDE_TEXT = re.compile(rf"\b{_RATIO}\b")


@dataclass(frozen=True)
class SplitRatio:
    new: int
    old: int

    @property
    def is_reverse(self) -> bool:
        """Fewer shares after than before: the only kind an RSA play wants."""
        return self.new < self.old

    def post_split_qty(self, pre_split_qty: int) -> int:
        """Whole shares expected after the split, rounding a fraction up — the
        round-up is what makes a one-share position worth buying."""
        if pre_split_qty < 0:
            raise ValueError("pre-split quantity cannot be negative")
        return math.ceil(pre_split_qty * self.new / self.old)

    def __str__(self) -> str:
        return f"{self.new}:{self.old}"


def parse_ratio(text: str) -> SplitRatio:
    """Read a whole string as a ratio; `ValueError` when it is not one."""
    match = _WHOLE.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        raise ValueError("ratio must use N:D format, for example 1:25")
    return _from_terms(match.group(1), match.group(2))


def canonical_ratio(text: str | None) -> str | None:
    """A ratio as the store keeps it, so two spellings of one split compare
    equal: its lowest whole terms ("1 : 20", "2:40" and "1:20" are all
    "1:20", the same split by `parse_ratio`'s reading). None for no ratio
    (None or blank). Text that is not a ratio (only an old row could hold
    one) comes back stripped, so it still equals itself and the store that
    holds it still opens."""
    if text is None or not str(text).strip():
        return None
    try:
        return str(parse_ratio(str(text)))
    except ValueError:
        return str(text).strip()


def find_ratio(text: str) -> tuple[SplitRatio, str] | None:
    """The first ratio written inside free text, with the text it was written
    as, or None. A match with a zero term is not a ratio and is passed over."""
    for match in _INSIDE_TEXT.finditer(text):
        try:
            return _from_terms(match.group(1), match.group(2)), match.group(0)
        except ValueError:
            continue
    return None


def _from_terms(new_text: str, old_text: str) -> SplitRatio:
    new, old = Fraction(new_text), Fraction(old_text)
    if new <= 0 or old <= 0:
        raise ValueError("ratio numerator and denominator must be positive")
    reduced = new / old
    return SplitRatio(reduced.numerator, reduced.denominator)
