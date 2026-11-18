#!/usr/bin/env python3
"""Reconstruct missing rsa_trades / rsa_positions rows from the audit log.

Until 735245e no CLI or TUI buy wrote the RSA ledger, so fills exist at the
brokers with nothing in rsa_trades for run_sweep / sell_arrived to find. The
enforcement audit log records every leg (broker, account_id, ticker, qty,
result), which is enough to rebuild those rows.

    PYTHONPATH=src python scripts/backfill_rsa_ledger.py --date 2026-08-28 --dry-run
    PYTHONPATH=src python scripts/backfill_rsa_ledger.py --date 2026-08-28 \
        --ratio KAPA=1:7 --ratio OMH=1:20

IMPORTANT: pass --exclude-broker for any broker whose audit "ok" rows are known
to be phantoms. Before 735245e the engine recorded ok for brokers that caught
their own SDK errors and returned False, so SoFi legs from 2026-08-28 claim
success for orders that were never placed.
"""

import argparse
import asyncio
import json
import sys
from collections import defaultdict


def load_ok_buy_legs(audit_path, date_prefix, exclude_brokers):
    legs = defaultdict(list)
    skipped = defaultdict(int)
    for line in open(audit_path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("kind") != "execute" or d.get("dry_run"):
            continue
        if not str(d.get("ts", "")).startswith(date_prefix):
            continue
        if d.get("result") != "ok":
            continue
        extra = d.get("extra") or {}
        if extra.get("side") != "buy":
            continue
        broker = d.get("broker")
        ticker = (extra.get("ticker") or "").upper()
        if not ticker:
            continue
        if broker in exclude_brokers:
            skipped[ticker] += 1
            continue
        legs[ticker].append({
            "broker": broker,
            "account_id": d.get("account_id"),
            "ok": True,
            "qty": extra.get("qty"),
        })
    return legs, skipped


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit", default="logs/audit.jsonl")
    ap.add_argument("--date", required=True, help="ISO date prefix, e.g. 2026-08-28")
    ap.add_argument("--ratio", action="append", default=[],
                    help="TICKER=RATIO override, repeatable (e.g. --ratio OMH=1:20)")
    ap.add_argument("--exclude-broker", action="append", default=[],
                    help="Broker whose audit 'ok' rows are phantoms, repeatable")
    ap.add_argument("--dry-run", action="store_true",
                    help="Show the plan; write nothing")
    args = ap.parse_args()

    overrides = {}
    for item in args.ratio:
        if "=" not in item:
            ap.error(f"--ratio expects TICKER=RATIO, got {item!r}")
        t, r = item.split("=", 1)
        overrides[t.strip().upper()] = r.strip()

    from datetime import date

    from orders.shared_engine import get_engine
    from rsa_domain.service import RsaService

    legs, skipped = load_ok_buy_legs(args.audit, args.date, set(args.exclude_broker))
    if not legs:
        print("No successful live buy legs found for", args.date)
        return 0

    engine = await get_engine()
    rsa = RsaService(engine.store_path)

    planned, blocked = [], []
    for ticker in sorted(legs):
        ratio = overrides.get(ticker)
        eff, signal_id = None, None
        if not ratio:
            terms = rsa.split_terms(ticker, date.today())
            if terms is not None:
                ratio, eff, signal_id = terms.ratio, terms.expected_split_date, terms.signal_id
        qty = next((l["qty"] for l in legs[ticker] if l.get("qty")), 1)
        row = (ticker, ratio, eff, signal_id, qty, legs[ticker])
        (planned if ratio else blocked).append(row)

    print(f"\nBackfill plan for {args.date}")
    print("=" * 66)
    for ticker, ratio, eff, signal_id, qty, ls in planned:
        srcs = ", ".join(sorted({f"{l['broker']}" for l in ls}))
        print(f"  {ticker:<6} ratio={ratio:<7} qty={qty} legs={len(ls):<2} [{srcs}]")
    for ticker, *_rest, qty, ls in blocked:
        print(f"  {ticker:<6} SKIPPED — no split ratio ({len(ls)} legs); pass --ratio {ticker}=X:Y")
    for ticker, n in sorted(skipped.items()):
        print(f"  {ticker:<6} excluded {n} phantom leg(s) from --exclude-broker")
    print("=" * 66)

    if args.dry_run:
        print("\nDRY RUN — nothing written")
        return 0

    written = 0
    for ticker, ratio, eff, signal_id, qty, ls in planned:
        execution = {
            "ticker": ticker, "qty": qty, "dry_run": False,
            "results": [{k: v for k, v in l.items() if k != "qty"} for l in ls],
        }
        result = await engine.record_rsa_trade(
            ticker=ticker, split_ratio=ratio, execution=execution,
            expected_split_date=eff, signal_id=signal_id,
        )
        if result.get("ok"):
            written += 1
            print(f"  ✓ {ticker}: trade #{result['trade_id']}, "
                  f"{result['position_count']} position(s)")
        else:
            print(f"  ✗ {ticker}: {result.get('reason')}")

    print(f"\nWrote {written} trade(s); {len(blocked)} still need a ratio")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
