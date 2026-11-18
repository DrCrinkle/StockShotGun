"""`--mock-brokers`: a stand-in engine that touches no broker.

Every command runs its real code path against it, so a mock run differs from
a live one only in what the brokers would have said: every broker passes
pre-flight, every leg places (as a rehearsal, so nothing is written to the
RSA ledger or marked executed), and every broker holds one share of whatever
is asked for in one mock account.
"""

from __future__ import annotations

from itertools import count
from typing import Any

from brokers import registry
from brokers.accounts import BLIND_ACCOUNT_ID
from execution.ports import ExecutionResult, PlaceResult

MOCK_QUANTITY = 1


def mock_holdings(broker: str, symbol: str | None) -> dict[str, list[dict[str, Any]]]:
    return {f"MOCK-{broker.upper()}": [{"symbol": symbol or "MOCK", "quantity": MOCK_QUANTITY}]}


class MockEngine:
    """The `ExecutionEngine` methods an order run and a holdings read call."""

    def __init__(self) -> None:
        self._ids = count(1)
        self._proposals: dict[str, dict[str, Any]] = {}

    async def validate_targets(
        self,
        *,
        selected_brokers: list[str],
        action: str,
        quantity: float,
        ticker: str,
        price: float | None,
        timeout: float = 15.0,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        return list(selected_brokers), []

    async def propose_order(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None = None,
        price: float | None = None,
        dry_run: bool = True,
        accounts: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        names = [brokers] if isinstance(brokers, str) else list(brokers or [])
        accounts_by_broker = {b: list((accounts or {}).get(b) or [BLIND_ACCOUNT_ID]) for b in names}
        proposal_id = f"mock-{next(self._ids)}"
        proposal: dict[str, Any] = {
            "proposal_id": proposal_id,
            "estimated_usd": float(qty) * (price or 0.0),
            "brokers": names,
            "accounts_by_broker": accounts_by_broker,
            "leg_count": sum(len(a) for a in accounts_by_broker.values()),
            "ticker": ticker,
            "side": side,
            "qty": qty,
            "price": price,
            "dry_run": dry_run,
            "skipped_brokers": [],
        }
        self._proposals[proposal_id] = proposal
        return proposal

    async def execute_order(self, *, proposal_id: str, dry_run: bool = False) -> ExecutionResult:
        proposal = self._proposals[proposal_id]
        return ExecutionResult(
            proposal_id=proposal_id,
            dry_run=dry_run,
            ticker=proposal["ticker"],
            side=proposal["side"],
            qty=proposal["qty"],
            legs=tuple(
                PlaceResult(
                    broker=broker,
                    account_id=account_id,
                    ok=True,
                    dry_run=dry_run,
                    idempotency_key=f"{proposal_id}-{broker}-{account_id}",
                    detail="mock: no broker called",
                )
                for broker, ids in proposal["accounts_by_broker"].items()
                for account_id in ids
            ),
        )

    def account_scoped(self, broker: str) -> bool:
        """The registry's flag, so a mock run plans as the live estate would."""
        spec = registry.get(broker)
        return spec is not None and spec.account_scoped

    async def read_holdings(self, broker: str, symbol: str | None) -> Any:
        return mock_holdings(broker, symbol)

    async def get_holdings(
        self, ticker: str | None = None, brokers: list[str] | str | None = None
    ) -> dict[str, Any]:
        names = [brokers] if isinstance(brokers, str) else list(brokers or [])
        return {
            "ticker": ticker,
            "brokers": [
                {"broker": b, "ok": True, "holdings": mock_holdings(b, ticker)} for b in names
            ],
        }
