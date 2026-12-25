from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from rsa_domain import db
from rsa_domain.dates import next_on_or_after, parse_mmdd, to_mmdd
from rsa_domain.model import CalendarSignal, SplitFiling
from rsa_domain.ratio import find_ratio, parse_ratio

# Broker nicknames used in chat recaps -> registry names (a test holds the
# values to `brokers.registry.enabled_names()`).
BROKER_ALIAS_MAP = {
    "rh": "Robinhood",
    "robinhood": "Robinhood",
    "schwab": "Schwab",
    "fidelity": "Fidelity",
    "tradier": "Tradier",
    "tastytrade": "TastyTrade",
    "tasty": "TastyTrade",
    "public": "Public",
    "firstrade": "Firstrade",
    "fennel": "Fennel",
    "bbae": "BBAE",
    "sofi": "SoFi",
    "webull": "Webull",
    "wellsfargo": "WellsFargo",
    "wells": "WellsFargo",
    "chase": "Chase",
}


@dataclass(slots=True)
class UpcomingBuy:
    ticker: str
    date_mmdd: str | None
    ratio: str | None
    round_num: int | None
    notes: str
    raw_line: str


@dataclass(slots=True)
class StockBackItem:
    ticker: str
    detail: str
    brokers: list[str]
    raw_line: str


@dataclass(slots=True)
class ResearchSignal:
    """A ticker mentioned in the `RESEARCH POSTED` section — early signal.

    Date is the day research was posted (or the announced split date if the
    chat uses the same date for both). Not committed to a buy yet; the agent
    monitors these and promotes to a buy signal when ratio + firm date arrive.
    """

    ticker: str
    date_mmdd: str | None
    notes: str
    raw_line: str


@dataclass(slots=True)
class TBACandidate:
    """A ticker under the `TBA` section — known event, ratio and/or date pending.

    Common notes fields: `OTC`, `merger`, `ADR`, `delayed`, `round down`. The
    agent treats these as a long watchlist; promotion to an upcoming buy
    happens when the chat moves the ticker into `UPCOMING BUYS` with a
    firm date + ratio.
    """

    ticker: str
    ratio: str | None
    notes: str
    raw_line: str


@dataclass(slots=True)
class RecapParseResult:
    """Everything `parse_chat_recap` reads from a recap: all four signal tiers."""

    upcoming: list[UpcomingBuy]
    stock_back: list[StockBackItem]
    research: list[ResearchSignal]
    tba: list[TBACandidate]


def _line_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _buy_signal_key(
    ticker: str, target_date: str | None, ratio: str | None, round_num: int | None
) -> str:
    """A buy signal's key: its terms, never its notes. Signals written before
    round 6 keep the raw-line key they were given; identity is the terms
    (`_buy_signal_with_terms`), the key only has to be unique."""
    fields = (ticker.upper(), target_date or "", ratio or "", "" if round_num is None else str(round_num))
    return _line_hash("buy|" + "|".join(fields))


def _is_due_buy_signal(created_at: str, target_mmdd: str | None, today: date) -> bool:
    """A buy with no date is due now; a dated one is due from the first
    occurrence of its MM/DD on or after the day it was recorded. A date that
    cannot be read is never due: buying on a guess is worse than not buying."""
    if not target_mmdd:
        return True
    try:
        month, day = parse_mmdd(target_mmdd)
        created_date = datetime.fromisoformat(created_at).date()
    except ValueError:
        return False
    return next_on_or_after(month, day, created_date) <= today


# Starts like a date (`9/3`, `09/03`, `2026-09-03`); a section name never does.
_DATE_HEADER = re.compile(r"\d+\s*[/.-]\s*\d")


def _stored_mmdd(header: str) -> str:
    """The header's date as a stored MM/DD. One that cannot be read is kept as
    written: its buys stay listed and `_is_due_buy_signal` never calls them due."""
    try:
        month, day = parse_mmdd(header)
    except ValueError:
        return header
    return f"{month:02d}/{day:02d}"


def parse_chat_recap(text: str) -> RecapParseResult:
    """Parse all four signal tiers from a chat recap.

    Section grammar:
      - Section headers: lines that are `-TEXT-` (uppercase, no slashes)
      - Date subheaders: lines that are `-MM/DD-` (or `-M/D-`) — set the active date inside
        a section that uses date grouping (UPCOMING BUYS, RESEARCH POSTED)
      - Ticker lines: `TICKER - field - field - ...`, where a `N:D` part is
        the ratio, `round N` is the round number, and everything else is notes
      - Comment lines: start with `*` — skipped
    """
    section = ""
    active_date: str | None = None
    upcoming: list[UpcomingBuy] = []
    stock_back: list[StockBackItem] = []
    research: list[ResearchSignal] = []
    tba: list[TBACandidate] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue

        if line.startswith("-") and line.endswith("-"):
            header = line.strip("-").strip().lower()
            if _DATE_HEADER.match(header):
                active_date = _stored_mmdd(header)
            else:
                section = header
                active_date = None
            continue

        if line.startswith("*"):
            continue

        parts = [part.strip() for part in line.split(" - ")]
        ticker = parts[0].upper()
        fields = parts[1:]
        ratio: str | None = None

        if section == "upcoming buys":
            round_num = None
            notes = ""
            for part in fields:
                if _is_ratio(part):
                    ratio = part
                    continue
                round_match = re.search(r"round\s*(\d+)", part, re.IGNORECASE)
                if round_match:
                    round_num = int(round_match.group(1))
                    continue
                notes = f"{notes} | {part}" if notes else part
            upcoming.append(
                UpcomingBuy(
                    ticker=ticker,
                    date_mmdd=active_date,
                    ratio=ratio,
                    round_num=round_num,
                    notes=notes,
                    raw_line=line,
                )
            )

        elif section == "stocks back and latest":
            detail = " - ".join(fields)
            stock_back.append(
                StockBackItem(
                    ticker=ticker,
                    detail=detail,
                    brokers=_extract_brokers(detail),
                    raw_line=line,
                )
            )

        elif section == "research posted":
            research.append(
                ResearchSignal(
                    ticker=ticker,
                    date_mmdd=active_date,
                    notes=" | ".join(fields),
                    raw_line=line,
                )
            )

        elif section == "tba":
            note_parts: list[str] = []
            for part in fields:
                # Find the ratio anywhere in the segment — TBA entries like
                # "ENZN - OTC - 1:100 merger" carry the ratio embedded in notes.
                found = find_ratio(part) if ratio is None else None
                if found is not None:
                    ratio = found[1]
                    note_parts.append(part.replace(ratio, "").strip())
                else:
                    note_parts.append(part)
            tba.append(
                TBACandidate(
                    ticker=ticker,
                    ratio=ratio,
                    notes=" | ".join(p for p in note_parts if p),
                    raw_line=line,
                )
            )

    return RecapParseResult(
        upcoming=upcoming,
        stock_back=stock_back,
        research=research,
        tba=tba,
    )


def _is_ratio(text: str) -> bool:
    try:
        parse_ratio(text)
    except ValueError:
        return False
    return True


def _extract_brokers(detail: str) -> list[str]:
    found = []
    lowered = detail.lower()
    for alias, broker in BROKER_ALIAS_MAP.items():
        pattern = rf"(^|[^a-z0-9]){re.escape(alias)}([^a-z0-9]|$)"
        if re.search(pattern, lowered) and broker not in found:
            found.append(broker)
    return found


class AutomationRecapStore:
    def __init__(self, db_path: str):
        self.conn = db.open_signals(db_path)

    def _insert_new(self, sql: str, params: tuple[Any, ...]) -> bool:
        """Run an `INSERT ... ON CONFLICT(<unique key>) DO NOTHING`; True when
        a row was written. The one dedupe idiom for every keyed table: only a
        clash on the named key is ignored, any other constraint error raises."""
        return self.conn.execute(sql, params).rowcount == 1

    def record_recap(
        self, raw_text: str, result: RecapParseResult, now: datetime
    ) -> dict[str, int]:
        """Store one parsed recap, all four tiers, in one transaction.

        Upcoming buys become pending `buy_signals`; a stock-back line that is
        new or changed since the last recap becomes a pending sell trigger,
        superseding the ticker's pending one; research and TBA lines become
        active watchlist rows. Replaying a recap writes nothing new. Returns
        how many rows each tier added.
        """
        now_iso = now.isoformat()
        counts = {
            "new_buy_signals": 0,
            "new_sell_triggers": 0,
            "new_research": 0,
            "new_tba": 0,
        }
        with self.conn:
            self.conn.execute(
                "INSERT INTO recap_snapshots(created_at, recap_hash, raw_text) VALUES (?, ?, ?)",
                (now_iso, _line_hash(raw_text), raw_text),
            )

            for signal in result.upcoming:
                terms = db.buy_terms(
                    signal.ticker, signal.date_mmdd, signal.ratio, signal.round_num
                )
                existing = self._buy_signal_with_terms(*terms)
                if existing is None:
                    counts["new_buy_signals"] += self._insert_new(
                        """
                        INSERT INTO buy_signals(
                            ticker, target_date, ratio, round_num, notes, signal_key,
                            status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                        ON CONFLICT(signal_key) DO NOTHING
                        """,
                        (*terms, signal.notes, _buy_signal_key(*terms), now_iso),
                    )
                elif existing["status"] == "pending" and existing["notes"] != signal.notes:
                    self.conn.execute(
                        "UPDATE buy_signals SET notes = ? WHERE id = ?",
                        (signal.notes, existing["id"]),
                    )

            for item in result.stock_back:
                detail_hash = _line_hash(item.detail)
                existing = self.conn.execute(
                    "SELECT detail_hash FROM stock_back_state WHERE ticker = ?",
                    (item.ticker,),
                ).fetchone()
                self.conn.execute(
                    """
                    INSERT INTO stock_back_state(ticker, detail_hash, detail_text, brokers_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(ticker) DO UPDATE SET
                        detail_hash=excluded.detail_hash,
                        detail_text=excluded.detail_text,
                        brokers_json=excluded.brokers_json,
                        updated_at=excluded.updated_at
                    """,
                    (item.ticker, detail_hash, item.detail, json.dumps(item.brokers), now_iso),
                )
                if existing is not None and existing["detail_hash"] == detail_hash:
                    continue
                reason = "new" if existing is None else "changed"
                source_hash = _line_hash(f"{item.ticker}|{reason}|{detail_hash}")
                if self.conn.execute(
                    "SELECT 1 FROM pending_sell_triggers WHERE source_hash = ?", (source_hash,)
                ).fetchone():
                    # A detail seen before (it flipped back): its trigger
                    # exists, so nothing is added and nothing is superseded.
                    continue
                self._supersede_pending_sell(item, reason, source_hash, now_iso)
                counts["new_sell_triggers"] += 1

            for research in result.research:
                key = _line_hash(f"research|{research.ticker}|{research.date_mmdd}|{research.raw_line}")
                counts["new_research"] += self._insert_new(
                    """
                    INSERT INTO research_signals(
                        ticker, target_date, notes, signal_key, status, created_at
                    ) VALUES (?, ?, ?, ?, 'active', ?)
                    ON CONFLICT(signal_key) DO NOTHING
                    """,
                    (research.ticker, research.date_mmdd, research.notes, key, now_iso),
                )

            for candidate in result.tba:
                key = _line_hash(f"tba|{candidate.ticker}|{candidate.ratio}|{candidate.raw_line}")
                counts["new_tba"] += self._insert_new(
                    """
                    INSERT INTO tba_candidates(
                        ticker, ratio, notes, signal_key, status, created_at
                    ) VALUES (?, ?, ?, ?, 'active', ?)
                    ON CONFLICT(signal_key) DO NOTHING
                    """,
                    (candidate.ticker, candidate.ratio, candidate.notes, key, now_iso),
                )
        return counts

    def _buy_signal_with_terms(
        self, ticker: str, target_date: str | None, ratio: str | None, round_num: int | None
    ) -> sqlite3.Row | None:
        """The buy signal with these terms (in `db.buy_terms` form, as every
        writer stores them), whatever wrote it and whatever its status: the
        pending one if there is one, else the oldest."""
        return self.conn.execute(
            "SELECT id, status, notes FROM buy_signals WHERE UPPER(ticker) = UPPER(?) "
            "AND target_date IS ? AND ratio IS ? AND round_num IS ? "
            "ORDER BY status = 'pending' DESC, id ASC LIMIT 1",
            (ticker, target_date, ratio, round_num),
        ).fetchone()

    def _supersede_pending_sell(
        self, item: StockBackItem, reason: str, source_hash: str, now_iso: str
    ) -> None:
        """Add `item`'s pending sell trigger in place of the ticker's pending
        one, which becomes 'superseded' (kept for history, pointing at its
        successor). Its sales carry over: a broker or account that already
        sold for it is one the new trigger never sells at again. What it
        still owed does not carry: the new line names its own brokers."""
        previous = [
            int(row["id"])
            for row in self.conn.execute(
                "SELECT id FROM pending_sell_triggers WHERE ticker = ? AND status = 'pending'",
                (item.ticker,),
            )
        ]
        self.conn.executemany(
            "UPDATE pending_sell_triggers SET status = 'superseded' WHERE id = ?",
            [(trigger_id,) for trigger_id in previous],
        )
        cursor = self.conn.execute(
            """
            INSERT INTO pending_sell_triggers(
                ticker, reason, brokers_json, source_hash, status, created_at
            ) VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (item.ticker, reason, json.dumps(item.brokers), source_hash, now_iso),
        )
        new_id = cursor.lastrowid
        for trigger_id in previous:
            self.conn.execute(
                "UPDATE pending_sell_triggers SET superseded_by = ? WHERE id = ?",
                (new_id, trigger_id),
            )
            self.conn.execute(
                """
                INSERT INTO automation_targets(
                    kind, source_id, broker, account_id, state, note, updated_at
                )
                SELECT 'sell', ?, broker, account_id, state,
                       CASE WHEN state = 'held' THEN note ELSE 'sold for superseded trigger #' || source_id END, ?
                FROM automation_targets
                WHERE kind = 'sell' AND source_id = ? AND state IN ('done', 'placed', 'held')
                ON CONFLICT DO NOTHING
                """,
                (new_id, now_iso, trigger_id),
            )

    # --- what automate owes each source (`automation_targets`) -------------

    def automation_targets(self, kind: str, source_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT broker, account_id, state, note FROM automation_targets "
            "WHERE kind = ? AND source_id = ? ORDER BY broker, account_id",
            (kind, source_id),
        ).fetchall()

    def need_brokers(self, kind: str, source_id: int, brokers: list[str], now: datetime) -> None:
        """Add each of `brokers` the source has no row for as 'owed'. A broker
        already done, owed or released keeps its state."""
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            if not self._pending(kind, source_id):
                return
            self.conn.executemany(
                "INSERT INTO automation_targets(kind, source_id, broker, account_id, state, "
                "updated_at) VALUES (?, ?, ?, '', 'owed', ?) ON CONFLICT DO NOTHING",
                [(kind, source_id, broker, now.isoformat()) for broker in brokers],
            )

    def _pending(self, kind: str, source_id: int) -> bool:
        table = {'buy': 'buy_signals', 'sell': 'pending_sell_triggers'}[kind]
        return self.conn.execute(
            f"SELECT 1 FROM {table} WHERE id=? AND status='pending'", (source_id,)
        ).fetchone() is not None

    def finish_source(self, kind: str, source_id: int, empty: set[str], now: datetime) -> bool:
        """Final recheck in the same writer transaction as the terminal decision."""
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            if not self._pending(kind, source_id):
                return False
            for row in self.automation_targets(kind, source_id):
                if row['account_id'] or row['state'] in ('done', 'released'):
                    continue
                if kind != 'sell' or row['state'] != 'owed' or row['broker'] not in empty:
                    return False
            if kind == 'buy':
                self.mark_buy_signals_executed([source_id], now)
            else:
                self.mark_sell_triggers_executed([source_id], now)
            return True

    def claim_targets(
        self, kind: str, source_id: int, accounts: dict[str, list[str]], proposal_id: str, now: datetime
    ) -> bool:
        """Claim the whole proposal or none. A crash leaves a durable reconciliation hold."""
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            if not accounts or not self._pending(kind, source_id):
                return False
            seen = {(r['broker'], r['account_id']): r['state'] for r in self.automation_targets(kind, source_id)}
            for broker, ids in accounts.items():
                if seen.get((broker, '')) != 'owed' or any(
                    seen.get((broker, account)) in ('placed', 'released') for account in ids
                ):
                    return False
            self.conn.executemany(
                "UPDATE automation_targets SET state='held', note=?, updated_at=? "
                "WHERE kind=? AND source_id=? AND broker=? AND account_id=''",
                [(proposal_id, now.isoformat(), kind, source_id, b) for b in accounts],
            )
        return True

    def set_target_states(
        self,
        kind: str,
        source_id: int,
        states: list[tuple[str, str, str, str | None]],
        now: datetime,
        proposal_id: str | None = None,
    ) -> None:
        """Write `(broker, account_id, state, note)` rows in one transaction.
        A target that placed ('placed', or a broker 'done') never moves back:
        a later 'failed' or 'owed' for it is ignored."""
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            writes = [(source_id, *state) for state in states]
            if kind == 'sell' and proposal_id:
                # A recap may supersede a trigger during dispatch. Resolve only
                # holds inherited from this proposal, even after several edits.
                inherited = self.conn.execute(
                    "WITH RECURSIVE successors(id) AS ("
                    " SELECT superseded_by FROM pending_sell_triggers WHERE id=?"
                    " UNION SELECT t.superseded_by FROM pending_sell_triggers t JOIN successors s ON s.id=t.id) "
                    "SELECT source_id, broker FROM automation_targets JOIN successors ON id=source_id "
                    "WHERE kind='sell' AND account_id='' AND state='held' AND note=?",
                    (source_id, proposal_id),
                )
                for successor, name in inherited:
                    writes.extend((successor, *state) for state in states if state[0] == name)
            self.conn.executemany(
                """
                INSERT INTO automation_targets(
                    kind, source_id, broker, account_id, state, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, source_id, broker, account_id) DO UPDATE SET
                    state = excluded.state,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                WHERE automation_targets.state NOT IN ('placed', 'done', 'released')
                  AND (automation_targets.state != 'held' OR automation_targets.note = ?)
                """,
                [
                    (kind, target_id, broker, account_id, state, note, now.isoformat(), proposal_id)
                    for target_id, broker, account_id, state, note in writes
                ],
            )

    def get_due_buy_signals(self, today: date) -> list[sqlite3.Row]:
        rows = self.conn.execute(
            "SELECT * FROM buy_signals WHERE status = 'pending' ORDER BY id ASC"
        ).fetchall()
        return [
            row
            for row in rows
            if _is_due_buy_signal(row["created_at"], row["target_date"], today)
        ]

    def split_terms(self, ticker: str) -> tuple[str, str | None, int | None] | None:
        """`(ratio, split date as stored, buy_signal id)` for the newest staged
        signal on `ticker`, or None.

        The newest pending buy signal wins when it carries a ratio. Next is a
        'new' calendar signal: a ticker can be bought straight off a scan
        without being promoted. Its id is not returned, because
        `rsa_trades.signal_id` refers to buy_signals.
        """
        key = ticker.strip().upper()
        buy = self.conn.execute(
            "SELECT id, ratio, target_date FROM buy_signals "
            "WHERE UPPER(ticker) = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        if buy is not None and buy["ratio"]:
            return buy["ratio"], buy["target_date"], buy["id"]
        calendar = self.conn.execute(
            "SELECT ratio, effective_date FROM calendar_signals "
            "WHERE UPPER(ticker) = ? AND status = 'new' "
            "ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()
        if calendar is not None:
            return calendar["ratio"], calendar["effective_date"], None
        return None

    def get_pending_sell_triggers(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM pending_sell_triggers WHERE status = 'pending' ORDER BY id ASC"
        ).fetchall()

    def mark_buy_signals_executed(self, signal_ids: list[int], now: datetime) -> None:
        if not signal_ids:
            return
        placeholders = ",".join("?" for _ in signal_ids)
        self.conn.execute(
            f"UPDATE buy_signals SET status='executed', executed_at=? WHERE status='pending' AND id IN ({placeholders})",
            (now.isoformat(), *signal_ids),
        )
        self.conn.commit()

    def mark_sell_triggers_executed(
        self, trigger_ids: list[int], now: datetime
    ) -> None:
        if not trigger_ids:
            return
        placeholders = ",".join("?" for _ in trigger_ids)
        self.conn.execute(
            f"UPDATE pending_sell_triggers SET status='executed', executed_at=? WHERE status='pending' AND id IN ({placeholders})",
            (now.isoformat(), *trigger_ids),
        )
        self.conn.commit()

    # --- calendar signals (automated source feed, e.g. Nasdaq calendar) ---

    def upsert_calendar_signals(
        self,
        signals: list[CalendarSignal],
        source: str,
        now: datetime,
    ) -> dict[str, int]:
        """Idempotent ingest of CalendarSignal objects. New rows get status
        'new'; existing rows (any status) only bump last_seen — terminal
        states (dismissed/promoted/expired) are never resurrected."""
        now_iso = now.isoformat()
        counts = {"new": 0, "seen": 0}
        with self.conn:
            for signal in signals:
                key = _line_hash(
                    f"{source}|{signal.ticker}|{signal.ratio}|{signal.effective_date}"
                )
                inserted = self._insert_new(
                    """
                    INSERT INTO calendar_signals(
                        ticker, ratio, effective_date, source, raw_json,
                        signal_key, status, first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?)
                    ON CONFLICT(signal_key) DO NOTHING
                    """,
                    (
                        signal.ticker,
                        signal.ratio,
                        signal.effective_date,
                        source,
                        json.dumps(signal.raw),
                        key,
                        now_iso,
                        now_iso,
                    ),
                )
                if not inserted:
                    self.conn.execute(
                        "UPDATE calendar_signals SET last_seen = ? WHERE signal_key = ?",
                        (now_iso, key),
                    )
                counts["new" if inserted else "seen"] += 1
        return counts

    def list_calendar_signals(self, status: str | None = None) -> list[sqlite3.Row]:
        if status is None:
            return self.conn.execute(
                "SELECT * FROM calendar_signals "
                "ORDER BY effective_date IS NULL, effective_date, ticker"
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM calendar_signals WHERE status = ? "
            "ORDER BY effective_date IS NULL, effective_date, ticker",
            (status,),
        ).fetchall()

    def dismiss_calendar_signal(self, signal_id: int, reason: str, now: datetime) -> None:
        """Dismiss a 'new' calendar signal. Raises `ValueError` if the signal
        doesn't exist, and raises `ValueError` if it isn't in 'new' status —
        in particular this prevents dismissing an already-'promoted' signal,
        which would orphan its pending buy_signals row."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT * FROM calendar_signals WHERE id = ?", (signal_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"calendar signal {signal_id} not found")
            if row["status"] != "new":
                raise ValueError(
                    f"calendar signal {signal_id} is '{row['status']}', not 'new'"
                )
            self.conn.execute(
                "UPDATE calendar_signals SET status = 'dismissed', "
                "dismissed_reason = ?, last_seen = ? WHERE id = ?",
                (reason, now.isoformat(), signal_id),
            )

    def promote_calendar_signal(self, signal_id: int, now: datetime) -> int:
        """Promote a 'new' calendar signal into the actionable buy_signals
        queue (consumed by the automate due-buy path). Returns buy_signal id.

        If the signal's `effective_date` is None, the created buy_signals row
        gets `target_date` NULL — and `_is_due_buy_signal` treats a NULL
        target as immediately due, so a date-less promotion becomes an
        immediately-due buy in the automate path.

        Refuses to promote a signal whose `effective_date` has already
        passed: buy_signals only stores MM/DD (no year), so the due-buy
        resolver would reconstruct a passed date as next year's occurrence,
        mis-scheduling a real buy ~1 year out. With this guard in place, the
        MM/DD `target_date` produced below always resolves to the correct
        next occurrence. NULL effective_date stays allowed — that's the
        documented immediately-due behavior above.

        Also refuses when a buy signal with the same terms (ticker, date,
        ratio, no round) already exists, pending or executed."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT * FROM calendar_signals WHERE id = ?", (signal_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"calendar signal {signal_id} not found")
            if row["status"] != "new":
                raise ValueError(
                    f"calendar signal {signal_id} is '{row['status']}', not 'new'"
                )
            if (
                row["effective_date"] is not None
                and row["effective_date"] < now.date().isoformat()
            ):
                raise ValueError(
                    f"calendar signal {signal_id} effective date "
                    f"{row['effective_date']} has passed — expire or re-scan "
                    "instead of promoting"
                )

            target_mmdd = None
            if row["effective_date"]:
                target_mmdd = to_mmdd(date.fromisoformat(row["effective_date"]))

            terms = db.buy_terms(row["ticker"], target_mmdd, row["ratio"], None)
            existing = self._buy_signal_with_terms(*terms)
            if existing is not None:
                # One buy signal per set of terms: a second would buy again.
                raise ValueError(
                    f"buy signal #{existing['id']} ({existing['status']}) already has "
                    f"these terms; dismiss calendar signal {signal_id} instead"
                )
            key = _buy_signal_key(*terms)
            cursor = self.conn.execute(
                """
                INSERT INTO buy_signals(
                    ticker, target_date, ratio, round_num, notes,
                    signal_key, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    *terms,
                    f"promoted from calendar_signals #{signal_id} ({row['source']})",
                    key,
                    now.isoformat(),
                ),
            )
            buy_id = cursor.lastrowid
            assert buy_id is not None
            self.conn.execute(
                "UPDATE calendar_signals SET status = 'promoted', "
                "promoted_buy_signal_id = ?, last_seen = ? WHERE id = ?",
                (buy_id, now.isoformat(), signal_id),
            )
        return buy_id

    def upsert_edgar_leads(
        self, filings: list[SplitFiling], now: datetime
    ) -> dict[str, int]:
        """Idempotent ingest of SEC split filings, keyed on accession. New
        rows get status 'new'; existing rows (any status) only bump last_seen,
        so a dismissed lead is never resurrected by a re-scan."""
        now_iso = now.isoformat()
        counts = {"new": 0, "seen": 0}
        with self.conn:
            for filing in filings:
                inserted = self._insert_new(
                    """
                    INSERT INTO edgar_leads(
                        accession, ticker, cik, company, form, file_date, items,
                        url, raw_json, status, first_seen, last_seen
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                    ON CONFLICT(accession) DO NOTHING
                    """,
                    (
                        filing.accession,
                        filing.ticker,
                        filing.cik,
                        filing.company,
                        filing.form,
                        filing.file_date,
                        ",".join(filing.items),
                        filing.url,
                        json.dumps(filing.raw),
                        now_iso,
                        now_iso,
                    ),
                )
                if not inserted:
                    self.conn.execute(
                        "UPDATE edgar_leads SET last_seen = ? WHERE accession = ?",
                        (now_iso, filing.accession),
                    )
                counts["new" if inserted else "seen"] += 1
        return counts

    def list_edgar_leads(self, status: str | None = "new") -> list[sqlite3.Row]:
        """Leads newest-filed first, each with `calendar_signal_count`: how
        many calendar_signals rows share its ticker. A lead with a count of 0
        is a split no calendar has picked up yet: the early warning."""
        query = (
            "SELECT l.*, (SELECT COUNT(*) FROM calendar_signals c "
            "WHERE l.ticker IS NOT NULL AND c.ticker = l.ticker) "
            "AS calendar_signal_count FROM edgar_leads l"
        )
        params: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE l.status = ?"
            params = (status,)
        query += " ORDER BY l.file_date DESC, l.id DESC"
        return self.conn.execute(query, params).fetchall()

    def dismiss_edgar_lead(self, lead_id: int, reason: str, now: datetime) -> None:
        """Dismiss a 'new' lead with a reason (the audit trail). Raises
        `ValueError` if it doesn't exist or isn't 'new'."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT status FROM edgar_leads WHERE id = ?", (lead_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"edgar lead {lead_id} not found")
            if row["status"] != "new":
                raise ValueError(f"edgar lead {lead_id} is '{row['status']}', not 'new'")
            self.conn.execute(
                "UPDATE edgar_leads SET status = 'dismissed', "
                "dismissed_reason = ?, last_seen = ? WHERE id = ?",
                (reason, now.isoformat(), lead_id),
            )

    def expire_stale_calendar_signals(self, today: date, now: datetime) -> int:
        """Mark 'new' signals whose effective date has passed as expired.
        Signals with a NULL effective_date are never touched — there is no
        date to compare against, so they can't be considered stale."""
        with self.conn:
            cursor = self.conn.execute(
                "UPDATE calendar_signals SET status = 'expired', last_seen = ? "
                "WHERE status = 'new' AND effective_date IS NOT NULL "
                "AND effective_date < ?",
                (now.isoformat(), today.isoformat()),
            )
        return cursor.rowcount

    def _count_by(self, table: str, column: str) -> dict[str, int]:
        # table/column are trusted literals, never caller/user input — do not widen.
        # Assumes a NOT NULL status column on `table`.
        rows = self.conn.execute(
            f"SELECT {column} AS k, COUNT(*) AS n FROM {table} GROUP BY {column}"
        ).fetchall()
        return {row["k"]: row["n"] for row in rows}

    def status_counts(self) -> dict[str, dict[str, int]]:
        """Read-only status-count snapshot across the three signal/trigger
        tables the `status` CLI command reports on. Guarantees the stable
        default keys the CLI relies on even against an empty database."""
        calendar_signals = self._count_by("calendar_signals", "status")
        calendar_signals.setdefault("new", 0)

        buy_signals = self._count_by("buy_signals", "status")
        buy_signals.setdefault("pending", 0)

        pending_sell_triggers = self._count_by("pending_sell_triggers", "status")
        pending_sell_triggers.setdefault("pending", 0)

        return {
            "calendar_signals": calendar_signals,
            "buy_signals": buy_signals,
            "pending_sell_triggers": pending_sell_triggers,
        }

    def close(self) -> None:
        self.conn.close()
