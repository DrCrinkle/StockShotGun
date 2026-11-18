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

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from rsa_domain.dates import split_date_iso
from rsa_domain.ledger import LedgerTrade, RsaStore
from rsa_domain.ratio import SplitRatio, parse_ratio
from rsa_domain.recap import AutomationRecapStore, RecapParseResult, parse_chat_recap
from rsa_domain.signals import edgar, finra, nasdaq
from rsa_domain.signals.edgar import SplitFiling
from rsa_domain.signals.nasdaq import CalendarSignal
from rsa_domain.sweep import (
    HoldingsReader,
    SweepResult,
    SweepStatus,
    read_brokers,
    result_for_position,
    results_by_account,
)


@dataclass(frozen=True)
class SplitTerms:
    """What a buy needs to enter the ledger, read from a staged signal."""

    ratio: str
    expected_split_date: str | None  # ISO
    signal_id: int | None  # a buy_signals id, never a calendar_signals id


class InvalidSplitRatio(ValueError):
    """A ledger trade's stored ratio cannot be read, so it cannot be swept."""


# Results that carry no observation: nothing to record in the ledger.
_UNREAD = frozenset({SweepStatus.SKIPPED, SweepStatus.ERROR})


@dataclass(frozen=True)
class TradeSweep:
    trade: LedgerTrade
    results: list[SweepResult]  # one per position, in ledger order
    persisted_position_ids: list[int]


async def sweep_ticker(
    ticker: str,
    ratio: SplitRatio,
    pre_split_qty: int,
    brokers: list[str],
    read_holdings: HoldingsReader,
) -> list[SweepResult]:
    """Sweep a ticker with no ledger trade behind it: one result per account
    holding it at each broker (or one per broker holding nothing)."""
    readings = await read_brokers(brokers, ticker, read_holdings)
    return [
        result
        for reading in readings
        for result in results_by_account(reading, pre_split_qty, ratio)
    ]


@dataclass(frozen=True)
class RsaStatus:
    trades: list[LedgerTrade]  # newest first
    calendar_signals: dict[str, int]  # count per status
    buy_signals: dict[str, int]
    pending_sell_triggers: dict[str, int]


@dataclass(frozen=True)
class SignalSource:
    """A reverse-split calendar: a name for `calendar_signals.source` and a
    fetch that returns parsed signals (or raises)."""

    name: str
    fetch: Callable[[], Awaitable[list[CalendarSignal]]]


# The adapters' functions are looked up at call time, not bound here, so a
# test that replaces a module's fetch function also replaces it in the scan.
async def _fetch_nasdaq() -> list[CalendarSignal]:
    return nasdaq.parse_splits_payload(await nasdaq.fetch_splits_calendar())


async def _fetch_finra() -> list[CalendarSignal]:
    return finra.parse_daily_list_payload(await finra.fetch_daily_list())


def default_signal_sources() -> list[SignalSource]:
    """Nasdaq's splits calendar, then FINRA's OTC Daily List."""
    return [
        SignalSource(nasdaq.SOURCE_NAME, _fetch_nasdaq),
        SignalSource(finra.SOURCE_NAME, _fetch_finra),
    ]


EdgarFetch = Callable[[int], Awaitable[list[SplitFiling]]]


async def _fetch_edgar(lookback_days: int) -> list[SplitFiling]:
    return await edgar.fetch_split_filings(lookback_days=lookback_days)


@dataclass
class SignalScan:
    """One scan of every source. Sources fail independently: one upstream
    being down must not hide another's signals."""

    counts: dict[str, int] = field(
        default_factory=lambda: {"new": 0, "seen": 0, "expired": 0}
    )
    errors: dict[str, str] = field(default_factory=dict)  # source name -> message
    all_failed: bool = False

    def error_summary(self) -> str:
        return "; ".join(f"{source}: {message}" for source, message in self.errors.items())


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

    @contextmanager
    def _ledger(self) -> Iterator[RsaStore]:
        store = RsaStore(self.store_path)
        try:
            yield store
        finally:
            store.close()

    # --- the ledger ---------------------------------------------------------

    def trade(self, trade_id: int) -> LedgerTrade | None:
        with self._ledger() as ledger:
            return ledger.load_trade(trade_id)

    def status(self) -> RsaStatus:
        """Everything the Pulse dashboard polls: every trade with its
        positions' latest sweep state, and the signal queues' counts."""
        with self._ledger() as ledger:
            trades = ledger.load_trades()
        with self._signals() as store:
            counts = store.status_counts()
        return RsaStatus(
            trades=trades,
            calendar_signals=counts["calendar_signals"],
            buy_signals=counts["buy_signals"],
            pending_sell_triggers=counts["pending_sell_triggers"],
        )

    async def sweep_trade(
        self,
        trade_id: int,
        read_holdings: HoldingsReader,
        *,
        today: date,
        now: datetime,
        persist: bool,
        brokers: list[str] | None = None,
    ) -> TradeSweep:
        """Classify every position of a ledger trade (only those at `brokers`
        when given) against what its broker holds now, reading each broker
        once and all of them concurrently.

        With `persist`, each position whose holdings were actually read gets
        its state written to `sweep_state` + `sweep_history`; a skipped or
        failed read writes nothing, so it never overwrites a real observation.

        Raises `LookupError` when the trade does not exist and
        `InvalidSplitRatio` when its stored ratio cannot be read.
        """
        trade = self.trade(trade_id)
        if trade is None:
            raise LookupError(f"Trade {trade_id} not found")
        try:
            ratio = parse_ratio(trade.split_ratio)
        except ValueError as exc:
            raise InvalidSplitRatio(str(exc)) from exc

        positions = [p for p in trade.positions if brokers is None or p.broker in brokers]
        readings = {
            reading.broker: reading
            for reading in await read_brokers(
                sorted({p.broker for p in positions}), trade.ticker, read_holdings
            )
        }
        results = [
            result_for_position(
                readings[p.broker],
                p.id,
                p.account_id,
                p.pre_split_qty,
                ratio,
                trade.expected_split_date,
                today,
            )
            for p in positions
        ]

        persisted: list[int] = []
        if persist:
            with self._ledger() as ledger:
                for result in results:
                    if result.position_id is None or result.status in _UNREAD:
                        continue
                    ledger.record_sweep(
                        position_id=result.position_id,
                        status=result.status,
                        observed_qty=result.observed_qty,
                        expected_post_qty=result.expected_post_qty,
                        observed_at=now.isoformat(),
                        details=result.details or None,
                    )
                    persisted.append(result.position_id)
        return TradeSweep(trade, results, persisted)

    def split_terms(self, ticker: str, today: date) -> SplitTerms | None:
        """The split ratio and date a staged signal already knows for
        `ticker`, so a buy can be recorded without retyping them."""
        with self._signals() as store:
            found = store.split_terms(ticker)
        if found is None:
            return None
        ratio, stored_date, signal_id = found
        return SplitTerms(ratio, split_date_iso(stored_date, today), signal_id)

    # --- chat recaps --------------------------------------------------------

    def ingest_recap(
        self, recap_text: str, now: datetime
    ) -> tuple[RecapParseResult, dict[str, int]]:
        """Parse a chat recap and store all four tiers (buys, stock-back sell
        triggers, research, TBA). Returns the parse and how many rows each
        tier added; replaying a recap adds none."""
        result = parse_chat_recap(recap_text)
        with self._signals() as store:
            counts = store.record_recap(recap_text, result, now)
        return result, counts

    # --- calendar signals -------------------------------------------------

    async def scan_signals(
        self, now: datetime, sources: list[SignalSource] | None = None
    ) -> SignalScan:
        """Fetch every source into `calendar_signals`, then expire 'new'
        signals whose date has passed. When every source fails nothing is
        expired: a scan that saw nothing has no evidence about staleness."""
        sources = default_signal_sources() if sources is None else sources
        scan = SignalScan()
        with self._signals() as store:
            for source in sources:
                try:
                    signals = await source.fetch()
                except Exception as exc:  # noqa: BLE001 — an upstream outage is routine
                    scan.errors[source.name] = str(exc)
                    continue
                stored = store.upsert_calendar_signals(signals, source=source.name, now=now)
                scan.counts["new"] += stored["new"]
                scan.counts["seen"] += stored["seen"]
            scan.all_failed = bool(sources) and len(scan.errors) == len(sources)
            if not scan.all_failed:
                scan.counts["expired"] = store.expire_stale_calendar_signals(
                    today=now.date(), now=now
                )
        return scan

    def list_signals(self, status: str | None) -> list[dict[str, Any]]:
        """Calendar signals with `status` (every status when None), soonest
        effective date first."""
        with self._signals() as store:
            return [dict(row) for row in store.list_calendar_signals(status=status)]

    def dismiss_signal(self, signal_id: int, reason: str, now: datetime) -> None:
        """Raises `ValueError` unless the signal exists and is 'new'."""
        with self._signals() as store:
            store.dismiss_calendar_signal(signal_id, reason=reason, now=now)

    def promote_signal(self, signal_id: int, now: datetime) -> int:
        """Queue a 'new' signal as a pending buy; returns the buy_signals id.
        Raises `ValueError` when it cannot be promoted."""
        with self._signals() as store:
            return store.promote_calendar_signal(signal_id, now=now)

    # --- SEC EDGAR leads (discovery only, ADR 0008) ------------------------

    async def scan_split_filings(
        self, lookback_days: int, now: datetime, fetch: EdgarFetch | None = None
    ) -> tuple[dict[str, int], list[dict[str, Any]]]:
        """Store filings that mention a reverse split as leads, then return
        `(counts, every 'new' lead)` without the raw search payload. A fetch
        failure raises."""
        filings = await (fetch or _fetch_edgar)(lookback_days)
        with self._signals() as store:
            counts = store.upsert_edgar_leads(filings, now=now)
            leads = [
                {key: row[key] for key in row.keys() if key != "raw_json"}
                for row in store.list_edgar_leads(status="new")
            ]
        return counts, leads

    async def find_split_filings(
        self, ticker: str, lookback_days: int
    ) -> tuple[str | None, list[SplitFiling]]:
        """`(cik, filings)` for one issuer, newest first; `(None, [])` when the
        SEC has no CIK for the ticker. Unstored. A fetch failure raises."""
        cik = await edgar.resolve_cik(ticker)
        if cik is None:
            return None, []
        return cik, await edgar.fetch_split_filings(lookback_days=lookback_days, cik=cik)

    def dismiss_edgar_lead(self, lead_id: int, reason: str, now: datetime) -> None:
        """Raises `ValueError` unless the lead exists and is 'new'."""
        with self._signals() as store:
            store.dismiss_edgar_lead(lead_id, reason=reason, now=now)
