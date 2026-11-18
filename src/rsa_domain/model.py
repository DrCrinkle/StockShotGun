"""The RSA domain's value types, with no dependency on a store or a source.

The ledger, the sweep and the signal store share these; the signal sources
(nasdaq, finra, edgar) produce them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SweepStatus(StrEnum):
    """Where a position stands after the split. Member order is the order a
    sweep's status summary lists them in."""

    SHARE_ARRIVED = "share_arrived"
    PROCESSING = "processing"
    FRACTIONAL_PENDING = "fractional_pending"
    AWAITING_SPLIT = "awaiting_split"
    AMBIGUOUS = "ambiguous"
    SKIPPED = "skipped"
    ERROR = "error"


@dataclass(frozen=True)
class CalendarSignal:
    """A reverse split announced on a splits calendar."""

    ticker: str
    ratio: str  # normalized "N:D", reverse splits only (N < D)
    effective_date: str | None  # ISO YYYY-MM-DD, None if unparseable
    company: str
    raw: dict[str, Any] = field(compare=False)


@dataclass(frozen=True)
class SplitFiling:
    """An SEC filing that mentions a reverse split."""

    accession: str  # e.g. "0001213900-26-105209"
    cik: str  # 10-digit, zero-padded
    company: str
    tickers: tuple[str, ...]  # may be empty: not every filer has a symbol
    form: str
    file_date: str  # ISO YYYY-MM-DD
    items: tuple[str, ...]  # 8-K item codes, e.g. ("3.03", "5.03")
    url: str  # the first document of the filing seen in the results
    raw: dict[str, Any] = field(compare=False)

    @property
    def ticker(self) -> str | None:
        """Primary ticker: EDGAR lists the common stock first."""
        return self.tickers[0] if self.tickers else None
