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

import json
import sqlite3
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from brokers.accounts import is_blind
from brokers import holdings as holdings_reader
from rsa_domain.dates import split_date_iso
from rsa_domain.ledger import LedgerTrade, RsaStore
from rsa_domain.ratio import SplitRatio, canonical_ratio, parse_ratio
from rsa_domain.recap import AutomationRecapStore, RecapParseResult, parse_chat_recap
from rsa_domain.signals import edgar, finra, nasdaq
from rsa_domain.model import CalendarSignal, SplitFiling
from rsa_domain.sweep import (
    BrokerNotRegistered,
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


class TradeRefused(ValueError):
    """A buy was not written to the ledger, and why."""

    def __init__(self, message: str, trade_id: int | None = None) -> None:
        super().__init__(message)
        self.trade_id = trade_id  # the open trade it duplicates, if that is why


@dataclass(frozen=True)
class RecordedTrade:
    trade_id: int
    position_count: int
    # One line per blind leg that was split or kept; empty when none was blind.
    expansion_notes: list[str]


async def expand_blind_legs(
    ticker: str, legs: list[dict[str, Any]], read_holdings: HoldingsReader
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split each blind leg into one leg per account that holds `ticker`.

    A broker whose trade fn takes no account places one leg that it fans out
    across its own accounts, so the execution names no account ("primary").
    Recorded as one position, the other accounts would never be swept or
    sold. Holdings read back after the buy are the only evidence of the
    fan-out. Caveat: an account that already held `ticker` before this buy
    is indistinguishable from one this order filled, so it is included.

    A leg with a real account id is left alone. A blind leg whose holdings
    cannot be read, or that shows fewer than two accounts, stays one leg:
    never drop a recorded position.
    """
    expanded: list[dict[str, Any]] = []
    notes: list[str] = []
    for leg in legs:
        broker = leg.get("broker", "")
        if not is_blind(leg.get("account_id")):
            expanded.append(leg)
            continue
        try:
            holdings = await read_holdings(broker, ticker)
        except BrokerNotRegistered:
            expanded.append(leg)  # no broker here to ask; keep the leg as placed
            continue
        except Exception as exc:  # noqa: BLE001 — never lose a position to a holdings error
            notes.append(f"{broker}: holdings read failed ({exc}); kept 1 position")
            expanded.append(leg)
            continue
        accounts = sorted(
            account
            for account in holdings_reader.quantity_by_account(holdings, ticker)
            if not is_blind(account)
        )
        if len(accounts) < 2:
            if not accounts:
                notes.append(f"{broker}: no per-account holdings visible; kept 1 position")
            expanded.append(leg)
            continue
        expanded.extend({**leg, "account_id": account} for account in accounts)
        notes.append(f"{broker}: expanded 1 leg into {len(accounts)} accounts")
    return expanded, notes


@dataclass(frozen=True)
class DueBuy:
    """A pending buy signal whose day has come."""

    id: int
    ticker: str
    ratio: str | None
    expected_split_date: str | None


@dataclass(frozen=True)
class PendingSell:
    """A stock-back sell trigger not yet executed. `brokers` is the recap's
    broker list; empty when it named none."""

    id: int
    ticker: str
    brokers: list[str]


@dataclass(frozen=True)
class SourceTargets:
    """What automate has recorded for one source (a buy signal or a sell
    trigger): the brokers it needs, and the accounts at account-scoped
    brokers that placed or failed for it."""

    brokers: dict[str, str] = field(default_factory=dict)  # broker -> owed|done|released
    placed_accounts: dict[str, set[str]] = field(default_factory=dict)
    failed_accounts: dict[str, set[str]] = field(default_factory=dict)  # never placed
    # Given up: the broker no longer lists the account. Never sent again.
    released_accounts: dict[str, set[str]] = field(default_factory=dict)

    def owed(self) -> list[str]:
        return [b for b, state in self.brokers.items() if state == "owed"]

    @property
    def any_done(self) -> bool:
        return any(state == "done" for state in self.brokers.values())


# (broker, account_id or '' for the broker as a whole, state, note)
TargetState = tuple[str, str, str, str | None]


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


class LoopLimit(RuntimeError):
    """A per-trade router workflow needs human review before it can continue."""


class RsaService:
    def loop_step(self, trade_id: int, *, generation: int | None = None, cents: int = 0) -> int:
        """Claim a cycle or charge that cycle's sell batch before external I/O.

        Generations prevent a stale sweep from spending a newly reset budget.
        Never automatically reimburse a proposal with an uncertain outcome.
        """
        import time
        from decimal import Decimal
        from enforcement.safety_settings import max_daily_usd

        cap = int(Decimal(str(max_daily_usd())) * 100)
        with self._ledger() as ledger, ledger.conn as db:
            db.execute('BEGIN IMMEDIATE')
            if not ledger.get_trade(trade_id):
                raise LookupError('trade not found')
            now = time.time()
            db.execute('INSERT INTO rsa_loops(trade_id, started, cycles, spent_cents, cap_cents) '
                       'VALUES (?, ?, 0, 0, ?) ON CONFLICT DO NOTHING', (trade_id, now, cap))
            row = db.execute('SELECT * FROM rsa_loops WHERE trade_id=?', (trade_id,)).fetchone()
            if generation is not None and generation != row['generation']:
                raise LoopLimit('loop replaced while reading holdings')
            cap = min(row['cap_cents'], cap)
            stop = row['stopped']
            if not stop:
                if not 0 <= now - row['started'] < 720 * 3600:
                    stop = 'elapsed time'
                elif generation is None and row['cycles'] >= 30:
                    stop = 'cycle count'
                elif cents < 0 or row['spent_cents'] >= cap or row['spent_cents'] + cents > cap:
                    stop = 'cumulative spend'
            if stop:
                db.execute('UPDATE rsa_loops SET stopped=? WHERE trade_id=?', (stop, trade_id))
            else:
                db.execute('UPDATE rsa_loops SET cycles=cycles+?, spent_cents=spent_cents+?, cap_cents=? '
                           'WHERE trade_id=?', (int(generation is None), cents, cap, trade_id))
        if stop:
            raise LoopLimit(f'{stop} limit reached; operator review required')
        return int(row['generation'])

    def reset_loop(self, trade_id: int, reason: str) -> None:
        import time
        from decimal import Decimal
        from enforcement.safety_settings import max_daily_usd

        if not reason.strip():
            raise ValueError('review reason required')
        with self._ledger() as ledger, ledger.conn as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            recorded = db.execute('INSERT INTO rsa_loop_reviews SELECT trade_id, generation, ?, ? '
                                  'FROM rsa_loops WHERE trade_id=?', (now, reason.strip(), trade_id))
            if not recorded.rowcount:
                raise ValueError('unknown loop')
            db.execute('UPDATE rsa_loops SET generation=generation+1, started=?, cycles=0, spent_cents=0, '
                       'cap_cents=?, stopped=NULL WHERE trade_id=?',
                       (now, int(Decimal(str(max_daily_usd())) * 100), trade_id))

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
        # Recheck after network I/O even on proposal-only sweeps. Preserve skipped
        # siblings so the blind sell planner cannot mistake a subset for the whole.
        with self._ledger() as ledger:
            for result in results:
                if result.position_id is None or result.status in _UNREAD:
                    continue
                if persist:
                    accepted = ledger.record_sweep(
                        position_id=result.position_id,
                        status=result.status,
                        observed_qty=result.observed_qty,
                        expected_post_qty=result.expected_post_qty,
                        observed_at=now.isoformat(),
                        details=result.details or None,
                    )
                else:
                    accepted = ledger.may_observe(result.position_id, now.isoformat())
                if not accepted:
                    result.status = SweepStatus.SKIPPED
                    result.details = 'Already sold or a more recent sweep exists'
                elif persist:
                    persisted.append(result.position_id)
        return TradeSweep(trade, results, persisted)

    async def record_trade(
        self,
        *,
        ticker: str,
        split_ratio: str,
        execution: dict[str, Any],
        read_holdings: HoldingsReader,
        expected_split_date: str | None = None,
        signal_id: int | None = None,
    ) -> RecordedTrade:
        """Write a buy to the ledger: one trade, one position per leg that
        placed, each at the order's quantity. `execution` is the dict
        `execute_order` returned for the buy.

        A blind leg (a broker that fans out across its accounts itself) is
        first split into one position per account holding the ticker
        (`expand_blind_legs`), so the sweep sees every account.

        Raises `TradeRefused`, writing nothing, when the execution is for
        another ticker, was a dry run, placed no leg, has a quantity that is
        not a whole number >= 1, when the ratio or the ISO date cannot be
        read, or when an open trade for the same ticker and ratio already
        holds exactly these positions (a re-submission; `rsa_trades` has no
        natural key, so the dedupe lives here). A second buy of the same
        play with other quantities or accounts, or after the first was sold,
        is recorded.
        """
        execution_ticker = execution.get("ticker")
        if execution_ticker is not None and str(execution_ticker).upper() != ticker.upper():
            raise TradeRefused(
                f"ticker mismatch: called with ticker={ticker!r} but "
                f"execution['ticker']={execution_ticker!r} — refusing to "
                "record a trade that would be unsweepable under the "
                "wrong symbol"
            )
        ticker = ticker.upper()

        if execution.get("dry_run"):
            raise TradeRefused(
                "refusing to record a trade from a dry-run (rehearsal) "
                "execution — no live buy occurred, so there is nothing "
                "to sweep or sell"
            )

        if execution.get('side', 'buy') != 'buy':
            raise TradeRefused('only buy executions can open ledger positions')
        legs = [leg for leg in execution.get('results', []) if leg.get('ok') is True]
        if any(leg.get('dry_run') for leg in legs):
            raise TradeRefused('cannot record a dry-run leg as a live purchase')
        if not legs:
            raise TradeRefused(
                "execution has zero successful (ok=True) legs — "
                "nothing was bought, nothing to record"
            )

        qty = execution.get("qty")
        try:
            qty_float = float(qty)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise TradeRefused(f"execution qty {qty!r} is not a valid integer quantity")
        if not qty_float.is_integer() or qty_float < 1:
            raise TradeRefused(
                f"execution qty {qty!r} is not a whole number >= 1 — "
                "fractional RSA buys aren't supported by the "
                "pre_split_qty model"
            )
        pre_split_qty = int(qty_float)

        try:
            parse_ratio(split_ratio)
        except ValueError as exc:
            raise TradeRefused(f"invalid split_ratio {split_ratio!r}: {exc}") from exc

        if expected_split_date is not None:
            try:
                date.fromisoformat(expected_split_date)
            except ValueError as exc:
                raise TradeRefused(
                    "expected_split_date must be ISO YYYY-MM-DD, got "
                    f"{expected_split_date!r}: {exc}"
                ) from exc

        # A later holdings snapshot can differ even for the very same dispatch.
        keys = {
            (str(leg['broker']), str(leg.get('account_id') or ''), str(leg['idempotency_key']))
            for leg in legs if leg.get('idempotency_key')
        }
        blind = {str(leg['broker']) for leg in legs if is_blind(leg.get('account_id'))}
        fully_keyed = len(keys) == len(legs)
        legs, expansion_notes = await expand_blind_legs(ticker, legs, read_holdings)
        positions = [
            (str(leg["broker"]), str(leg.get("account_id") or ""), pre_split_qty)
            for leg in legs
        ]

        def shape(items: list[tuple[str, str, int]]) -> set[tuple[str, str, int]]:
            return {(b, '' if b in blind else a, q) for b, a, q in items}

        with self._ledger() as ledger:
            # No broker I/O while holding the writer slot. record_trade commits
            # the trade, positions and keys together; on refusal close rolls back.
            ledger.conn.execute('BEGIN IMMEDIATE')
            prior = ledger.prior_execution(keys)
            if prior is not None:
                raise TradeRefused(f'duplicate: execution already recorded in trade #{prior}', trade_id=prior)
            for existing in ledger.replay_candidates(ticker, legacy_only=fully_keyed):
                # Compared as splits, not text: "1 : 20" and "1:20" are one.
                if (
                    existing.ticker != ticker
                    or canonical_ratio(existing.split_ratio) != canonical_ratio(split_ratio)
                    or not existing.is_open
                ):
                    continue
                existing_keys = sorted(
                    (p.broker, p.account_id, p.pre_split_qty) for p in existing.positions
                )
                if shape(existing_keys) == shape(positions):
                    raise TradeRefused(
                        f"duplicate: open trade #{existing.id} for "
                        f"{ticker} {split_ratio} already has an "
                        "identical set of positions",
                        trade_id=existing.id,
                    )
            trade_id = ledger.record_trade(
                ticker,
                split_ratio,
                positions,
                expected_split_date=expected_split_date,
                signal_id=signal_id,
                execution_keys=keys if fully_keyed else None,
            )
        return RecordedTrade(trade_id, len(positions), expansion_notes)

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

    def due_buys(self, today: date) -> list[DueBuy]:
        """Pending buy signals due on or before `today`, oldest first."""
        with self._signals() as store:
            rows = store.get_due_buy_signals(today)
        return [
            DueBuy(int(r['id']), str(r['ticker']), r['ratio'], split_date_iso(r['target_date'], today))
            for r in rows
        ]

    def pending_sells(self) -> list[PendingSell]:
        """Sell triggers not yet executed, oldest first."""
        with self._signals() as store:
            rows = store.get_pending_sell_triggers()
        return [
            PendingSell(int(row["id"]), str(row["ticker"]), list(json.loads(row["brokers_json"])))
            for row in rows
        ]

    def mark_buy_executed(self, signal_id: int, now: datetime) -> None:
        with self._signals() as store:
            store.mark_buy_signals_executed([signal_id], now)

    def mark_sell_executed(self, trigger_id: int, now: datetime) -> None:
        with self._signals() as store:
            store.mark_sell_triggers_executed([trigger_id], now)

    def source_targets(self, kind: str, source_id: int) -> SourceTargets:
        """`kind` is 'buy' (a buy_signals id) or 'sell' (a trigger id)."""
        with self._signals() as store:
            found = store.automation_targets(kind, source_id)
        targets = SourceTargets()
        for row in found:
            broker, account_id, state = str(row["broker"]), str(row["account_id"]), str(row["state"])
            if not account_id:
                targets.brokers[broker] = state
            elif state == "placed":
                targets.placed_accounts.setdefault(broker, set()).add(account_id)
            elif state == "failed":
                targets.failed_accounts.setdefault(broker, set()).add(account_id)
            else:
                targets.released_accounts.setdefault(broker, set()).add(account_id)
        return targets

    def need_brokers(self, kind: str, source_id: int, brokers: list[str], now: datetime) -> None:
        """Add `brokers` to what the source needs; one it already has keeps
        its state (a done broker is never owed again)."""
        if not brokers:
            return
        with self._signals() as store:
            store.need_brokers(kind, source_id, brokers, now)

    def finish_source(self, kind: str, source_id: int, empty: set[str], now: datetime) -> bool:
        with self._signals() as store:
            return store.finish_source(kind, source_id, empty, now)

    def claim_targets(
        self, kind: str, source_id: int, accounts: dict[str, list[str]], proposal_id: str, now: datetime
    ) -> bool:
        with self._signals() as store:
            return store.claim_targets(kind, source_id, accounts, proposal_id, now)

    def set_target_states(
        self, kind: str, source_id: int, states: list[TargetState], now: datetime,
        proposal_id: str | None = None,
    ) -> None:
        """Record outcomes for a source in one transaction. A placed account
        or a done broker never moves back to failed or owed."""
        if not states:
            return
        with self._signals() as store:
            store.set_target_states(kind, source_id, states, now, proposal_id)

    @contextmanager
    def rehearsal(self) -> Iterator[RsaService]:
        """A service over a throwaway copy of this store, for a rehearsal
        that must run the live path (ingest, read the queues) and leave the
        real store exactly as it was."""
        with tempfile.TemporaryDirectory(prefix="ssg-rehearsal-") as scratch:
            copy_path = str(Path(scratch) / "rehearsal.sqlite3")
            if Path(self.store_path).exists():
                source = sqlite3.connect(self.store_path)
                target = sqlite3.connect(copy_path)
                try:
                    source.backup(target)
                finally:
                    target.close()
                    source.close()
            yield RsaService(copy_path)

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
