"""`status` command handler — read-only aggregate snapshot of RSA state for
the Pulse dashboard to poll (`RsaService.status`).

Follows the shared handler contract: (args, parser, context) in,
(ExitCode, data-dict) out. JSON envelope emission happens in main().
"""

from datetime import datetime
from typing import Any

from cli_runtime import ExitCode  # type: ignore[import-untyped]
from cli.common import store_path
from rsa_domain.ledger import LedgerPosition, LedgerTrade  # type: ignore[import-untyped]
from rsa_domain.service import RsaService  # type: ignore[import-untyped]


# The `status` envelope's keys (pinned by tests/test_cli_status.py; the
# dashboard reads them). The MCP `get_rsa_trade` tool names the same fields
# differently and renders its own.
def _position_to_dict(position: LedgerPosition) -> dict[str, Any]:
    return {
        "broker": position.broker,
        "account_id": position.account_id,
        "pre_split_qty": position.pre_split_qty,
        "status": position.status,
        "observed_qty": position.observed_qty,
        "sold_at": position.sold_at,
    }


def _trade_to_dict(trade: LedgerTrade) -> dict[str, Any]:
    return {
        "id": trade.id,
        "ticker": trade.ticker,
        "split_ratio": trade.split_ratio,
        "expected_split_date": trade.expected_split_date,
        "created_at": trade.created_at,
        "positions": [_position_to_dict(p) for p in trade.positions],
    }


def _print_status(data: dict[str, Any]) -> None:
    trades = data["trades"]
    if not trades:
        print("No RSA trades on record.")
    for trade in trades:
        print(
            f"  [{trade['id']:>4}] {trade['ticker']:<6} {trade['split_ratio']:<8} "
            f"expected {trade['expected_split_date'] or 'unknown'}"
        )
        for position in trade["positions"]:
            status = position["status"] or "never-swept"
            print(
                f"        {position['broker']:<12} {position['account_id']:<10} "
                f"pre={position['pre_split_qty']:<4} status={status}"
            )

    for label, counts in (
        ("calendar_signals", data["calendar_signals"]),
        ("buy_signals", data["buy_signals"]),
        ("pending_sell_triggers", data["pending_sell_triggers"]),
    ):
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
        print(f"  {label}: {summary}")


async def _run_status(
    args, parser, context, now: datetime | None = None
) -> tuple[ExitCode, dict[str, Any]]:
    now = now or datetime.now()
    status = RsaService(store_path(args)).status()
    result: dict[str, Any] = {
        "generated_at": now.isoformat(),
        "trades": [_trade_to_dict(trade) for trade in status.trades],
        "calendar_signals": status.calendar_signals,
        "buy_signals": status.buy_signals,
        "pending_sell_triggers": status.pending_sell_triggers,
    }

    if context.output_format != "json":
        _print_status(result)

    return ExitCode.SUCCESS, result
