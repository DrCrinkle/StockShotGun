"""The RSA domain's one SQLite file: how it is opened and what it holds.

The ledger (`RsaStore`) and the signal store (`AutomationRecapStore`) share
the file but each opens its own connection here. Only the ledger enforces
foreign keys; the signal store never has, and turning it on would make an
existing file's dangling `promoted_buy_signal_id` an error.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rsa_domain.ratio import canonical_ratio

# A buy signal's terms: (ticker, target_date, ratio, round_num).
BuyTerms = tuple[str, str | None, str | None, int | None]


def buy_terms(ticker: str, target_date: Any, ratio: Any, round_num: Any) -> BuyTerms:
    """A buy signal's terms as the store keeps them, the one form every
    writer stores and every lookup, grouping and index compares: a missing
    date, ratio or round is NULL, never '' (the index reads both as '', the
    lookups did not); the ratio is in its lowest terms (`canonical_ratio`);
    a round written as digits is a number."""
    date = str(target_date).strip() if target_date is not None else ""
    if isinstance(round_num, str):
        stripped = round_num.strip()
        round_value: Any = int(stripped) if stripped.isdigit() else (stripped or None)
    else:
        round_value = round_num
    return ticker, date or None, canonical_ratio(ratio), round_value

# The CREATE scripts as the stores have always run them. SQLite stores each
# statement's text verbatim, so the indentation is kept as it was.
LEDGER_SCHEMA = """
            CREATE TABLE IF NOT EXISTS rsa_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                split_ratio TEXT NOT NULL,
                expected_split_date TEXT,
                signal_id INTEGER,
                notes TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rsa_loops (
                trade_id INTEGER PRIMARY KEY REFERENCES rsa_trades(id),
                started REAL NOT NULL, cycles INTEGER NOT NULL, spent_cents INTEGER NOT NULL,
                cap_cents INTEGER NOT NULL, stopped TEXT, generation INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS rsa_loop_reviews (
                trade_id INTEGER NOT NULL REFERENCES rsa_trades(id), generation INTEGER NOT NULL,
                reviewed_at REAL NOT NULL, reason TEXT NOT NULL,
                PRIMARY KEY(trade_id, generation)
            );

            CREATE TABLE IF NOT EXISTS rsa_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER NOT NULL REFERENCES rsa_trades(id),
                broker TEXT NOT NULL,
                account_id TEXT NOT NULL DEFAULT '',
                pre_split_qty INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(trade_id, broker, account_id)
            );

            CREATE INDEX IF NOT EXISTS ix_rsa_trades_ticker ON rsa_trades(ticker);

            -- Keys identify original dispatch legs, not expanded holdings snapshots.
            CREATE TABLE IF NOT EXISTS rsa_execution_legs (
                broker TEXT NOT NULL, account_id TEXT NOT NULL, execution_key TEXT NOT NULL,
                trade_id INTEGER NOT NULL REFERENCES rsa_trades(id),
                PRIMARY KEY (broker, account_id, execution_key)
            );
            CREATE INDEX IF NOT EXISTS ix_rsa_execution_trade ON rsa_execution_legs(trade_id);

            -- A confirmed disposition can predate the first holdings observation.
            CREATE TABLE IF NOT EXISTS rsa_position_sales (
                position_id INTEGER PRIMARY KEY REFERENCES rsa_positions(id),
                sold_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sweep_state (
                position_id INTEGER PRIMARY KEY REFERENCES rsa_positions(id),
                status TEXT NOT NULL,
                observed_qty REAL,
                expected_post_qty INTEGER,
                first_checked TEXT NOT NULL,
                last_checked TEXT NOT NULL,
                sold_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sweep_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                position_id INTEGER NOT NULL REFERENCES rsa_positions(id),
                observed_at TEXT NOT NULL,
                status TEXT NOT NULL,
                observed_qty REAL,
                expected_post_qty INTEGER,
                details TEXT
            );
            """

SIGNALS_SCHEMA = """
            CREATE TABLE IF NOT EXISTS recap_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                recap_hash TEXT NOT NULL,
                raw_text TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS stock_back_state (
                ticker TEXT PRIMARY KEY,
                detail_hash TEXT NOT NULL,
                detail_text TEXT NOT NULL,
                brokers_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pending_sell_triggers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                reason TEXT NOT NULL,
                brokers_json TEXT NOT NULL,
                source_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                executed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS buy_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                target_date TEXT,
                ratio TEXT,
                round_num INTEGER,
                notes TEXT,
                signal_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                executed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS research_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                target_date TEXT,
                notes TEXT,
                signal_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                promoted_at TEXT
            );

            CREATE TABLE IF NOT EXISTS tba_candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                ratio TEXT,
                notes TEXT,
                signal_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                promoted_at TEXT
            );

            CREATE TABLE IF NOT EXISTS calendar_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                ratio TEXT NOT NULL,
                effective_date TEXT,
                source TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                signal_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                dismissed_reason TEXT,
                promoted_buy_signal_id INTEGER REFERENCES buy_signals(id),
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );

            -- SEC filings that mention a reverse split (ADR 0008). Kept out
            -- of calendar_signals: a fresh filing often has no ratio yet,
            -- and calendar_signals.ratio is NOT NULL and part of its key.
            CREATE TABLE IF NOT EXISTS edgar_leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession TEXT NOT NULL UNIQUE,
                ticker TEXT,
                cik TEXT NOT NULL,
                company TEXT NOT NULL,
                form TEXT NOT NULL,
                file_date TEXT NOT NULL,
                items TEXT NOT NULL,
                url TEXT NOT NULL,
                raw_json TEXT NOT NULL,
                status TEXT NOT NULL,
                dismissed_reason TEXT,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_edgar_leads_ticker ON edgar_leads(ticker);

            -- What `automate` owes each source and what placed for it, so a
            -- later run sends only where the source is still owed and never
            -- re-places. `kind` is 'buy' (a buy_signals id) or 'sell' (a
            -- pending_sell_triggers id). A row with account_id '' is a broker
            -- the source needs: 'owed', 'done' or 'released' (given up because
            -- the broker is no longer configured). A row with an account id is
            -- one account at an account-scoped broker: 'placed', 'failed', or
            -- 'released' (the broker no longer lists it).
            CREATE TABLE IF NOT EXISTS automation_targets (
                kind TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                broker TEXT NOT NULL,
                account_id TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL,
                note TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (kind, source_id, broker, account_id)
            );
            """


_ONE_PENDING_SELL_PER_TICKER = "ux_pending_sell_triggers_one_per_ticker"
_ONE_PENDING_BUY_PER_TERMS = "ux_buy_signals_one_pending_per_terms"
# Marks a store whose buy terms are in `buy_terms` form; also serves the
# terms lookup (`AutomationRecapStore._buy_signal_with_terms`).
_CANONICAL_BUY_TERMS = "ix_buy_signals_terms"


def _has_index(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _add_superseded_by(conn: sqlite3.Connection, table: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if "superseded_by" not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN superseded_by INTEGER")


def _migrate_signals(conn: sqlite3.Connection) -> None:
    """Bring a signal store of any age up to date. Each step runs on every
    open and, once its index exists, only reads."""
    _one_pending_sell_per_ticker(conn)
    _canonical_buy_terms(conn)
    _one_pending_buy_per_terms(conn)


def _canonical_buy_terms(conn: sqlite3.Connection) -> None:
    """Before round 7 the recap stored a ratio as written ("1 : 20") and a
    calendar promotion stored it reduced ("1:20"), and an old row could hold
    '' where another held NULL. The terms lookup, the grouping and the
    one-pending index each compared that text differently, so one split
    could be two pending buys (bought twice), and a store holding a NULL and
    a '' duplicate could not be opened (the index read both as '').

    Every buy signal, whatever its status, is rewritten in `buy_terms` form
    (an executed one too, so a later line for the same split finds it). The
    one-pending index is dropped first, both so the rewrite cannot trip it
    and so `_one_pending_buy_per_terms` runs again and collapses the
    duplicates the rewrite reveals. Its marker index is created last.
    """
    if _has_index(conn, _CANONICAL_BUY_TERMS):
        return
    conn.execute(f"DROP INDEX IF EXISTS {_ONE_PENDING_BUY_PER_TERMS}")
    rewrites = []
    for row in conn.execute(
        "SELECT id, ticker, target_date, ratio, round_num FROM buy_signals"
    ).fetchall():
        stored = (row["ticker"], row["target_date"], row["ratio"], row["round_num"])
        terms = buy_terms(*stored)
        if terms != stored:
            rewrites.append((*terms[1:], row["id"]))
    conn.executemany(
        "UPDATE buy_signals SET target_date = ?, ratio = ?, round_num = ? WHERE id = ?",
        rewrites,
    )
    conn.execute(
        f"CREATE INDEX {_CANONICAL_BUY_TERMS} "
        "ON buy_signals(UPPER(ticker), target_date, ratio, round_num)"
    )


def _one_pending_sell_per_ticker(conn: sqlite3.Connection) -> None:
    """Before round 5 a changed stock-back line added a pending trigger without
    retiring the one before it, and `automate` sold full holdings for each.
    The newest pending trigger per ticker stays pending; each older one is
    marked 'superseded' and points at it. A unique index then holds the rule.
    """
    if _has_index(conn, _ONE_PENDING_SELL_PER_TICKER):
        return
    _add_superseded_by(conn, "pending_sell_triggers")
    newest_pending = (
        "(SELECT MAX(n.id) FROM pending_sell_triggers AS n "
        "WHERE n.ticker = pending_sell_triggers.ticker AND n.status = 'pending')"
    )
    conn.execute(
        f"UPDATE pending_sell_triggers SET status = 'superseded', superseded_by = {newest_pending} "
        f"WHERE status = 'pending' AND id < {newest_pending}"
    )
    conn.execute(
        f"CREATE UNIQUE INDEX {_ONE_PENDING_SELL_PER_TICKER} "
        "ON pending_sell_triggers(ticker) WHERE status = 'pending'"
    )


# A target state's weight when two signals' targets are merged: what placed
# outranks what is still owed, which outranks what was given up.
_TARGET_RANK = (
    "CASE {} WHEN 'placed' THEN 3 WHEN 'done' THEN 3 "
    "WHEN 'failed' THEN 2 WHEN 'owed' THEN 2 ELSE 1 END"
)


def _one_pending_buy_per_terms(conn: sqlite3.Connection) -> None:
    """Before round 6 a buy signal was keyed on its raw recap line, so a
    recap that edited only a line's notes added a second pending signal and
    `automate` bought again. Signals are grouped by terms (ticker, date,
    ratio, round; a missing field matches a missing field):

    - a group with a settled (executed) signal: every pending one in it is
      superseded by the oldest settled one, which is left as it was;
    - otherwise the oldest pending signal stays pending and each other one
      is superseded by it, its automation targets carried over (a target
      keeps its strongest state: placed or done over failed or owed over
      released), so the keeper neither buys again where a duplicate placed
      nor gives up an account one still owed.

    Executed signals keep their status (`_canonical_buy_terms` may respell
    their terms). A unique index then holds one pending signal per set of
    terms. `_canonical_buy_terms` drops that index once, so this runs again
    over a round-6 store; a superseded signal is never a keeper.
    """
    if _has_index(conn, _ONE_PENDING_BUY_PER_TERMS):
        return
    _add_superseded_by(conn, "buy_signals")
    groups: dict[tuple[object, ...], list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT id, ticker, target_date, ratio, round_num, status FROM buy_signals ORDER BY id"
    ):
        ticker, *rest = buy_terms(row["ticker"], row["target_date"], row["ratio"], row["round_num"])
        groups.setdefault((str(ticker).upper(), *rest), []).append(row)
    for group in groups.values():
        pending = [r["id"] for r in group if r["status"] == "pending"]
        # Only an executed signal settles its terms. A superseded one is
        # history: when this runs again over a store it already collapsed,
        # it must not retire the live keeper onto its own duplicate.
        settled = [r["id"] for r in group if r["status"] == "executed"]
        if settled:
            keeper, superseded = settled[0], pending
        elif len(pending) > 1:
            keeper, superseded = pending[0], pending[1:]
            for source_id in superseded:
                conn.execute(
                    "INSERT INTO automation_targets("
                    "kind, source_id, broker, account_id, state, note, updated_at) "
                    "SELECT 'buy', ?, broker, account_id, state, note, updated_at "
                    "FROM automation_targets WHERE kind = 'buy' AND source_id = ? "
                    "ON CONFLICT(kind, source_id, broker, account_id) DO UPDATE SET "
                    "state = excluded.state, note = excluded.note, "
                    "updated_at = excluded.updated_at "
                    f"WHERE {_TARGET_RANK.format('excluded.state')} > "
                    f"{_TARGET_RANK.format('automation_targets.state')}",
                    (keeper, source_id),
                )
        else:
            continue
        conn.executemany(
            "UPDATE buy_signals SET status = 'superseded', superseded_by = ? WHERE id = ?",
            [(keeper, source_id) for source_id in superseded],
        )
    conn.execute(
        f"CREATE UNIQUE INDEX {_ONE_PENDING_BUY_PER_TERMS} ON buy_signals("
        "UPPER(ticker), IFNULL(target_date, ''), IFNULL(ratio, ''), IFNULL(round_num, '')"
        ") WHERE status = 'pending'"
    )


def _open(
    db_path: str,
    schema: str,
    *,
    foreign_keys: bool,
    migrate: Callable[[sqlite3.Connection], None] | None = None,
) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(schema)
    if migrate is not None:
        migrate(conn)
    conn.commit()
    return conn


def open_ledger(db_path: str) -> sqlite3.Connection:
    """A connection with the ledger tables in place and foreign keys on."""
    return _open(db_path, LEDGER_SCHEMA, foreign_keys=True)


def open_signals(db_path: str) -> sqlite3.Connection:
    """A connection with the signal tables in place and migrated, foreign
    keys off."""
    return _open(db_path, SIGNALS_SCHEMA, foreign_keys=False, migrate=_migrate_signals)
