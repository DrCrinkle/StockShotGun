"""The RSA application service: every RSA operation a surface can ask for.

The CLI handlers and the ExecutionEngine's MCP tools are adapters over this
module. They render its results into their own contracts (a JSON envelope, an
MCP dict) and never reimplement the work.

Each operation opens the stores it needs and closes them before returning, so
a service is just a database path and is cheap to build per call. The ledger
(`RsaStore`) and the signal store (`AutomationRecapStore`) share one SQLite
file but keep separate connections: only the ledger turns on foreign keys.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date

from rsa_domain.dates import split_date_iso
from rsa_domain.recap import AutomationRecapStore


@dataclass(frozen=True)
class SplitTerms:
    """What a buy needs to enter the ledger, read from a staged signal."""

    ratio: str
    expected_split_date: str | None  # ISO
    signal_id: int | None  # a buy_signals id, never a calendar_signals id


class RsaService:
    def __init__(self, store_path: str) -> None:
        self.store_path = store_path

    @contextmanager
    def _signals(self) -> Iterator[AutomationRecapStore]:
        store = AutomationRecapStore(self.store_path)
        try:
            yield store
        finally:
            store.close()

    def split_terms(self, ticker: str, today: date) -> SplitTerms | None:
        """The split ratio and date a staged signal already knows for
        `ticker`, so a buy can be recorded without retyping them."""
        with self._signals() as store:
            found = store.split_terms(ticker)
        if found is None:
            return None
        ratio, stored_date, signal_id = found
        return SplitTerms(ratio, split_date_iso(stored_date, today), signal_id)
