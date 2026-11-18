"""The one RSA SQLite file: both stores open it through rsa_domain.db."""

from __future__ import annotations

from rsa_domain.ledger import RsaStore
from rsa_domain.recap import AutomationRecapStore


def _tables(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def test_only_the_ledger_enforces_foreign_keys(tmp_path):
    path = str(tmp_path / "rsa.db")
    ledger = RsaStore(path)
    signals = AutomationRecapStore(path)
    assert ledger.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert signals.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 0


def test_both_stores_share_one_file(tmp_path):
    path = str(tmp_path / "nested" / "rsa.db")
    ledger = RsaStore(path)
    signals = AutomationRecapStore(path)
    assert {"rsa_trades", "rsa_positions", "sweep_state", "sweep_history"} <= _tables(
        signals.conn
    )
    assert {"buy_signals", "calendar_signals", "edgar_leads"} <= _tables(ledger.conn)
