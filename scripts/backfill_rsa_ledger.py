#!/usr/bin/env python3
"""Reconstruct missing rsa_trades / rsa_positions rows from the audit log.

Until 735245e no CLI or TUI buy wrote the RSA ledger, so fills exist at the
brokers with nothing in rsa_trades for run_sweep / sell_arrived to find. The
enforcement audit log records every leg (broker, account_id, ticker, qty,
result), which is enough to rebuild those rows. Each ticker's legs are written
through `RsaService.record_trade`, the same call a live buy makes, so the
ledger's dedupe and blind-leg expansion apply.

    PYTHONPATH=src python scripts/backfill_rsa_ledger.py --date 2026-08-28 --dry-run
    PYTHONPATH=src python scripts/backfill_rsa_ledger.py --date 2026-08-28 \
        --ratio KAPA=1:7 --ratio OMH=1:20

IMPORTANT: pass --exclude-broker for any broker whose audit "ok" rows are known
to be phantoms. Before 735245e the engine recorded ok for brokers that caught
their own SDK errors and returned False, so SoFi legs from 2026-08-28 claim
success for orders that were never placed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import settings
from brokers.accounts import is_blind
from rsa_domain.ratio import canonical_ratio
from rsa_domain.service import RsaService, TradeRefused
from rsa_domain.sweep import HoldingsReader

Emit = Callable[[str], None]


@dataclass(frozen=True)
class AuditLegs:
    """Placed live buy legs from one day of the audit log, by ticker."""

    legs: dict[str, list[dict[str, Any]]]
    excluded: dict[str, int]  # ticker -> legs dropped by --exclude-broker


@dataclass(frozen=True)
class PlannedTrade:
    ticker: str
    ratio: str | None  # None: no ratio known, so the ticker cannot be written
    split_date: str | None
    signal_id: int | None
    legs: list[dict[str, Any]]  # one per broker account, each with its own `qty`


def load_ok_buy_legs(audit_path: Path, date_prefix: str, exclude_brokers: set[str]) -> AuditLegs:
    """Every live buy leg the audit log recorded as placed on `date_prefix`."""
    legs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    excluded: dict[str, int] = defaultdict(int)
    with open(audit_path, encoding="utf-8") as audit:
        for line in audit:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("kind") != "execute" or entry.get("dry_run"):
                continue
            if not str(entry.get("ts", "")).startswith(date_prefix):
                continue
            if entry.get("result") != "ok":
                continue
            extra = entry.get("extra") or {}
            if extra.get("side") != "buy":
                continue
            ticker = (extra.get("ticker") or "").upper()
            if not ticker:
                continue
            broker = entry.get("broker")
            if broker in exclude_brokers:
                excluded[ticker] += 1
                continue
            legs[ticker].append(
                {"broker": broker, "account_id": entry.get("account_id"), "ok": True,
                 "qty": extra.get("qty")}
            )
    return AuditLegs(dict(legs), dict(excluded))


def _by_account(legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One leg per broker account, holding everything that account bought. A
    leg logged without a quantity leaves its account's total unknown (None),
    which `record_trade` refuses."""
    accounts: dict[tuple[Any, Any], dict[str, Any]] = {}
    for leg in legs:
        key = (leg["broker"], leg["account_id"])
        held = accounts.get(key)
        if held is None:
            accounts[key] = dict(leg)
        elif held["qty"] is None or leg["qty"] is None:
            held["qty"] = None
        else:
            held["qty"] += leg["qty"]
    return list(accounts.values())


def plan_trades(
    found: AuditLegs, rsa: RsaService, overrides: dict[str, str], today: date
) -> list[PlannedTrade]:
    """One trade per ticker, under the `--ratio` override or a staged signal's terms."""
    planned: list[PlannedTrade] = []
    for ticker in sorted(found.legs):
        legs = _by_account(found.legs[ticker])
        ratio = overrides.get(ticker)
        split_date: str | None = None
        signal_id: int | None = None
        if not ratio:
            terms = rsa.split_terms(ticker, today)
            if terms is not None:
                ratio, split_date, signal_id = (
                    terms.ratio, terms.expected_split_date, terms.signal_id
                )
        planned.append(PlannedTrade(ticker, ratio, split_date, signal_id, legs))
    return planned


def _stored_with_other_quantities(rsa: RsaService, planned: PlannedTrade) -> int | None:
    """The open trade that already holds exactly these accounts for this split
    at other quantities. This script once stored every account at the first
    leg's quantity, so a rerun must not add those buys a second time.
    `record_trade` itself refuses an identical set."""
    blind = {str(leg["broker"]) for leg in planned.legs if is_blind(leg["account_id"])}

    def account(broker: str, account_id: str | None) -> tuple[str, str]:
        return broker, "" if broker in blind else account_id or ""

    wanted = {account(str(leg["broker"]), leg["account_id"]): leg["qty"] for leg in planned.legs}
    for trade in rsa.status().trades:
        if (
            trade.ticker != planned.ticker
            or not trade.is_open
            or canonical_ratio(trade.split_ratio) != canonical_ratio(planned.ratio)
        ):
            continue
        stored = {(account(p.broker, p.account_id), p.pre_split_qty) for p in trade.positions}
        if {key for key, _ in stored} == set(wanted) and stored != set(wanted.items()):
            return trade.id
    return None


async def backfill(
    *,
    audit_path: Path,
    store_path: str,
    date_prefix: str,
    overrides: dict[str, str],
    exclude_brokers: set[str],
    dry_run: bool,
    read_holdings: HoldingsReader,
    today: date,
    emit: Emit = print,
) -> int:
    """Print the plan and, unless `dry_run`, write it. Returns trades written.

    `read_holdings` is asked only for a blind leg (a broker that fans an order
    out across its accounts itself), to split it into one position per account.
    """
    found = load_ok_buy_legs(audit_path, date_prefix, exclude_brokers)
    if not found.legs:
        emit(f"No successful live buy legs found for {date_prefix}")
        return 0

    rsa = RsaService(store_path)
    plan = plan_trades(found, rsa, overrides, today)
    writable = [p for p in plan if p.ratio]
    blocked = [p for p in plan if not p.ratio]

    emit(f"\nBackfill plan for {date_prefix}")
    emit("=" * 66)
    for p in writable:
        brokers = ", ".join(sorted({str(leg["broker"]) for leg in p.legs}))
        qty = ",".join("?" if leg["qty"] is None else f"{leg['qty']:g}" for leg in p.legs)
        emit(f"  {p.ticker:<6} ratio={p.ratio:<7} qty={qty} legs={len(p.legs):<2} [{brokers}]")
    for p in blocked:
        emit(f"  {p.ticker:<6} SKIPPED — no split ratio ({len(p.legs)} legs); "
             f"pass --ratio {p.ticker}=X:Y")
    for ticker, n in sorted(found.excluded.items()):
        emit(f"  {ticker:<6} excluded {n} phantom leg(s) from --exclude-broker")
    emit("=" * 66)

    if dry_run:
        emit("\nDRY RUN — nothing written")
        return 0

    written = 0
    for p in writable:
        assert p.ratio is not None
        stored = _stored_with_other_quantities(rsa, p)
        if stored is not None:
            emit(f"  ✗ {p.ticker}: open trade #{stored} already holds these accounts at other "
                 "quantities; nothing added, its quantities need correcting by hand")
            continue
        execution = {
            "ticker": p.ticker,
            "dry_run": False,
            "results": p.legs,
        }
        try:
            recorded = await rsa.record_trade(
                ticker=p.ticker,
                split_ratio=p.ratio,
                execution=execution,
                read_holdings=read_holdings,
                expected_split_date=p.split_date,
                signal_id=p.signal_id,
            )
        except TradeRefused as refused:
            emit(f"  ✗ {p.ticker}: {refused}")
            continue
        written += 1
        emit(f"  ✓ {p.ticker}: trade #{recorded.trade_id}, "
             f"{recorded.position_count} position(s)")
        for note in recorded.expansion_notes:
            emit(f"     {note}")

    emit(f"\nWrote {written} trade(s); {len(blocked)} still need a ratio")
    return written


async def _live_holdings(broker: str, symbol: str) -> Any:
    """The shared engine's holdings read, built only when a blind leg needs it."""
    from orders.rsa_reader import ledger_reader
    from orders.shared_engine import get_engine

    return await ledger_reader(await get_engine())(broker, symbol)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--audit", default=str(settings.audit_log_path()),
                    help="Audit log to read (default: the enforcement gate's, settings.audit_log_path)")
    ap.add_argument("--db-path", default=None,
                    help="Store to write (default: SSG_DB_PATH, else the project store)")
    ap.add_argument("--date", required=True, help="ISO date prefix, e.g. 2026-08-28")
    ap.add_argument("--ratio", action="append", default=[],
                    help="TICKER=RATIO override, repeatable (e.g. --ratio OMH=1:20)")
    ap.add_argument("--exclude-broker", action="append", default=[],
                    help="Broker whose audit 'ok' rows are phantoms, repeatable")
    ap.add_argument("--dry-run", action="store_true", help="Show the plan; write nothing")
    args = ap.parse_args(argv)
    for item in args.ratio:
        if "=" not in item:
            ap.error(f"--ratio expects TICKER=RATIO, got {item!r}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    overrides = {
        ticker.strip().upper(): ratio.strip()
        for ticker, ratio in (item.split("=", 1) for item in args.ratio)
    }
    asyncio.run(
        backfill(
            audit_path=Path(args.audit),
            store_path=args.db_path or settings.store_path(),
            date_prefix=args.date,
            overrides=overrides,
            exclude_brokers=set(args.exclude_broker),
            dry_run=args.dry_run,
            read_holdings=_live_holdings,
            today=date.today(),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
