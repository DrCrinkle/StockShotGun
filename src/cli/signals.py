"""`signals` command handler — scan the reverse-split sources (Nasdaq splits
calendar + FINRA OTC Daily List) into the calendar_signals table, or list
what's staged. The scan itself is `RsaService.scan_signals`.

Follows the shared handler contract: (args, parser, context) in,
(ExitCode, data-dict) out. JSON envelope emission happens in main().
"""

from datetime import datetime
from typing import Any

from cli_runtime import (  # type: ignore[import-untyped]
    CliRuntimeError,
    ExitCode,
)
from cli.common import store_path
from rsa_domain.service import RsaService, SignalSource  # type: ignore[import-untyped]


def _print_signals(
    signals_action: str,
    counts: dict[str, int] | None,
    rows: list[dict[str, Any]],
    errors: dict[str, str],
) -> None:
    if counts is not None:
        print(
            f"Scan complete: {counts['new']} new, {counts['seen']} seen, "
            f"{counts['expired']} expired"
        )
        for source, message in errors.items():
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
    sources: list[SignalSource] | None = None,
    now: datetime | None = None,
) -> tuple[ExitCode, dict[str, Any]]:
    rsa = RsaService(store_path(args))
    counts: dict[str, int] | None = None
    errors: dict[str, str] = {}
    if args.signals_action == "scan":
        scan = await rsa.scan_signals(now or datetime.now(), sources)
        if scan.all_failed:
            raise CliRuntimeError(
                "Failed to fetch every split source: " + scan.error_summary(),
                ExitCode.INTERNAL_ERROR,
                details={"source": ",".join(scan.errors), "errors": scan.errors},
            )
        counts, errors = scan.counts, scan.errors

    # scan shows what's actionable (new); list defaults to everything.
    status_filter = args.status or ("new" if args.signals_action == "scan" else None)
    rows = rsa.list_signals(status_filter)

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
