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

            CREATE TABLE IF NOT EXISTS rsa_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER NOT NULL REFERENCES rsa_trades(id),
                broker TEXT NOT NULL,
                account_id TEXT NOT NULL DEFAULT '',
                pre_split_qty INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(trade_id, broker, account_id)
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


def _migrate_signals(conn: sqlite3.Connection) -> None:
    """Bring a signal store of any age to one pending sell trigger per ticker.

    Before round 5 a changed stock-back line added a pending trigger without
    retiring the one before it, and `automate` sold full holdings for each.
    The newest pending trigger per ticker stays pending; each older one is
    marked 'superseded' and points at it. A unique index then holds the rule.
    It runs on every open; once the index exists it only reads.
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
        (_ONE_PENDING_SELL_PER_TICKER,),
    ).fetchone():
        return
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(pending_sell_triggers)")}
    if "superseded_by" not in columns:
        conn.execute("ALTER TABLE pending_sell_triggers ADD COLUMN superseded_by INTEGER")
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
