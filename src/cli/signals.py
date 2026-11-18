"""`signals` command handler — scan the reverse-split sources (Nasdaq splits
calendar + FINRA OTC Daily List) into the calendar_signals table, or list
what's staged.

Follows the shared handler contract: (args, parser, context) in,
(ExitCode, data-dict) out. JSON envelope emission happens in main().
"""

import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from rsa_domain.recap import AutomationRecapStore  # type: ignore[import-untyped]
from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
)
from cli.common import store_path
from rsa_domain.signals import finra  # type: ignore[import-untyped]
from rsa_domain.signals.nasdaq import (  # type: ignore[import-untyped]
    SOURCE_NAME,
    CalendarSignal,
    fetch_splits_calendar,
    parse_splits_payload,
)

Fetcher = Callable[[], Awaitable[list[CalendarSignal]]]


async def _default_fetcher() -> list[CalendarSignal]:
    payload = await fetch_splits_calendar()
    return parse_splits_payload(payload)


async def _default_finra_fetcher() -> list[CalendarSignal]:
    return finra.parse_daily_list_payload(await finra.fetch_daily_list())


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _print_signals(
    signals_action: str,
    counts: dict[str, int] | None,
    rows: list[dict[str, Any]],
    errors: dict[str, str] | None = None,
) -> None:
    if signals_action == "scan":
        print(
            f"Scan complete: {counts['new']} new, {counts['seen']} seen, "
            f"{counts['expired']} expired"
        )
        for source, message in (errors or {}).items():
            print(f"  warning: {source} failed: {message}")
    if not rows:
        print("No calendar signals.")
        return
    for row in rows:
        print(
            f"  [{row['id']:>4}] {row['ticker']:<6} {row['ratio']:<8} "
            f"effective {row['effective_date'] or 'unknown':<12} {row['status']}"
        )


async def _run_signals(
    args,
    parser,
    context,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
    finra_fetcher: Fetcher | None = None,
) -> tuple[ExitCode, dict[str, Any]]:
    now = now or datetime.now()
    store = AutomationRecapStore(store_path(args))
    try:
        counts: dict[str, int] | None = None
        errors: dict[str, str] = {}
        if args.signals_action == "scan":
            counts = {"new": 0, "seen": 0, "expired": 0}
            sources: list[tuple[str, Fetcher]] = [
                (SOURCE_NAME, fetcher or _default_fetcher),
                (finra.SOURCE_NAME, finra_fetcher or _default_finra_fetcher),
            ]
            # Sources fail independently; only all-failed is an error exit.
            for source_name, fetch in sources:
                try:
                    signals = await fetch()
                except Exception as exc:  # noqa: BLE001 — routine upstream failure
                    errors[source_name] = str(exc)
                    continue
                source_counts = store.upsert_calendar_signals(
                    signals, source=source_name, now=now
                )
                counts["new"] += source_counts["new"]
                counts["seen"] += source_counts["seen"]
            if len(errors) == len(sources):
                raise CliRuntimeError(
                    "Failed to fetch every split source: "
                    + "; ".join(f"{k}: {v}" for k, v in errors.items()),
                    ExitCode.INTERNAL_ERROR,
                    details={"source": ",".join(errors), "errors": errors},
                )
            counts["expired"] = store.expire_stale_calendar_signals(
                today=now.date(), now=now
            )

        # scan shows what's actionable (new); list defaults to everything.
        status_filter = args.status or (
            "new" if args.signals_action == "scan" else None
        )
        rows = [
            _row_to_dict(row) for row in store.list_calendar_signals(status=status_filter)
        ]

        if context.output_format != "json":
            _print_signals(args.signals_action, counts, rows, errors)

        result: dict[str, Any] = {
            "action": args.signals_action,
            "status_filter": status_filter,
            "signals": rows,
        }
        if counts is not None:
            result["counts"] = counts
        if errors:
            result["errors"] = errors
        return ExitCode.SUCCESS, result
    finally:
        store.close()
