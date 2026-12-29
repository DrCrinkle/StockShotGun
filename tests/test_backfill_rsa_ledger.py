"""`scripts/backfill_rsa_ledger.py` rebuilds ledger rows from the audit log.

These run its core on a tiny audit log and a temp store, never building the real
engine.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from rsa_domain.service import RsaService

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "backfill_rsa_ledger", ROOT / "scripts" / "backfill_rsa_ledger.py"
)
assert _spec and _spec.loader
backfill_script = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = backfill_script  # dataclasses resolve their module by name
_spec.loader.exec_module(backfill_script)


def _leg(broker: str, account_id: str, ticker: str, *, result="ok", side="buy",
         dry_run=False, ts="2026-08-28T14:00:00+00:00", qty: Any = 1.0) -> dict[str, Any]:
    return {
        "ts": ts, "kind": "execute", "broker": broker, "account_id": account_id,
        "dry_run": dry_run, "result": result,
        "extra": {"ticker": ticker, "side": side, "qty": qty},
    }


def _audit(tmp_path: Path) -> Path:
    rows = [
        _leg("Fennel", "F-1", "kapa"),
        _leg("Fennel", "F-2", "KAPA"),
        _leg("SoFi", "S-1", "KAPA"),  # phantom, excluded below
        _leg("Public", "P-1", "OMH"),  # no ratio anywhere: blocked
        _leg("Fennel", "F-1", "KAPA", result="error"),
        _leg("Fennel", "F-1", "KAPA", side="sell"),
        _leg("Fennel", "F-1", "KAPA", dry_run=True),
        _leg("Fennel", "F-1", "KAPA", ts="2026-08-29T14:00:00+00:00"),
    ]
    path = tmp_path / "audit.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n\nnot json\n")
    return path


async def _no_holdings_read(broker: str, symbol: str) -> Any:
    raise AssertionError("no leg is blind, so holdings are never read")


def _run(
    tmp_path: Path, *, dry_run: bool, audit: Path | None = None
) -> tuple[int, list[str], str]:
    store = str(tmp_path / "store.sqlite3")
    lines: list[str] = []
    written = asyncio.run(
        backfill_script.backfill(
            audit_path=audit or _audit(tmp_path),
            store_path=store,
            date_prefix="2026-08-28",
            overrides={"KAPA": "1:7"},
            exclude_brokers={"SoFi"},
            dry_run=dry_run,
            read_holdings=_no_holdings_read,
            today=date(2026, 8, 30),
            emit=lines.append,
        )
    )
    return written, lines, store


def test_dry_run_prints_the_plan_and_writes_nothing(tmp_path: Path):
    written, lines, store = _run(tmp_path, dry_run=True)

    text = "\n".join(lines)
    assert written == 0
    assert "KAPA   ratio=1:7" in text and "legs=2" in text
    assert "OMH    SKIPPED" in text
    assert "KAPA   excluded 1 phantom leg(s)" in text
    assert "DRY RUN" in text
    assert RsaService(store).status().trades == []


def test_a_real_run_records_each_ticker_with_a_ratio_through_the_service(tmp_path: Path):
    written, lines, store = _run(tmp_path, dry_run=False)

    assert written == 1
    (trade,) = RsaService(store).status().trades
    assert (trade.ticker, trade.split_ratio) == ("KAPA", "1:7")
    assert sorted((p.broker, p.account_id, p.pre_split_qty) for p in trade.positions) == [
        ("Fennel", "F-1", 1),
        ("Fennel", "F-2", 1),
    ]
    assert any(line.startswith(f"  ✓ KAPA: trade #{trade.id}") for line in lines)


def _audit_of(tmp_path: Path, *rows: dict[str, Any]) -> Path:
    path = tmp_path / "quantities.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    return path


def test_each_account_is_recorded_at_the_quantity_it_bought(tmp_path: Path):
    audit = _audit_of(
        tmp_path,
        _leg("Fennel", "F-1", "KAPA", qty=1.0),
        _leg("Fennel", "F-2", "KAPA", qty=2.0),
        _leg("Robinhood", "R-1", "KAPA", qty=5.0),
        _leg("Robinhood", "R-1", "KAPA", qty=3.0),  # a second buy in the same account
    )
    written, lines, store = _run(tmp_path, dry_run=False, audit=audit)

    assert written == 1
    (trade,) = RsaService(store).status().trades
    assert sorted((p.account_id, p.pre_split_qty) for p in trade.positions) == [
        ("F-1", 1), ("F-2", 2), ("R-1", 8),
    ]
    assert any("qty=1,2,8" in line for line in lines)


def test_a_leg_with_no_quantity_is_refused_not_guessed(tmp_path: Path):
    audit = _audit_of(tmp_path, _leg("Fennel", "F-1", "KAPA", qty=None))
    written, lines, store = _run(tmp_path, dry_run=False, audit=audit)

    assert written == 0
    assert any("✗ KAPA" in line and "qty None" in line for line in lines)
    assert RsaService(store).status().trades == []


def test_a_rerun_is_refused_as_a_duplicate_not_written_twice(tmp_path: Path):
    _run(tmp_path, dry_run=False)
    written, lines, store = _run(tmp_path, dry_run=False)

    assert written == 0
    assert any("✗ KAPA: duplicate" in line for line in lines)
    assert len(RsaService(store).status().trades) == 1


def test_a_rerun_over_wrong_old_quantities_names_the_trade_and_adds_none(tmp_path: Path):
    """The script once stored every account at the first leg's quantity. A
    rerun computes other quantities for the same buys: still one trade."""
    legs = [("Fennel", "F-1", 1.0), ("Fennel", "F-2", 2.0), ("Robinhood", "R-1", 5.0)]
    old = _audit_of(tmp_path, *(_leg(b, a, "KAPA", qty=1.0) for b, a, _ in legs))
    assert _run(tmp_path, dry_run=False, audit=old)[0] == 1

    audit = _audit_of(tmp_path, *(_leg(b, a, "KAPA", qty=q) for b, a, q in legs))
    written, lines, store = _run(tmp_path, dry_run=False, audit=audit)

    assert written == 0
    (trade,) = RsaService(store).status().trades
    assert any(f"trade #{trade.id}" in line and "other quantities" in line for line in lines)


def test_main_parses_its_arguments(tmp_path: Path):
    assert backfill_script.main(
        ["--audit", str(_audit(tmp_path)), "--db-path", str(tmp_path / "s.sqlite3"),
         "--date", "2026-08-28", "--ratio", "kapa=1:7", "--dry-run"]
    ) == 0
