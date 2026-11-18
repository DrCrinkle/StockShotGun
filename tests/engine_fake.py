"""One stand-in for `ExecutionEngine` shared by every order-flow test.

Each method keeps the real engine method's parameters exactly (names, kinds,
defaults); `test_order_submission.py` holds the two in step. A test scripts
only what it cares about: brokers that fail pre-flight, proposals or
executions to hand back in call order, holdings per broker. Everything else
is generated the way the real engine shapes it, so an unscripted order goes
through as a clean placement.
"""

from __future__ import annotations

from typing import Any


class FakeEngine:
    def __init__(
        self,
        *,
        store_path: str = ":memory:",
        preflight_failures: dict[str, str] | None = None,
        proposals: list[dict[str, Any] | Exception | None] | None = None,
        executions: list[dict[str, Any] | Exception | None] | None = None,
        holdings: dict[str, Any] | None = None,
    ) -> None:
        self.store_path = store_path
        self.preflight_failures = dict(preflight_failures or {})
        # Scripted per call, consumed in order. `None` (or running out) means
        # "generate it": a proposal over the requested brokers, an execution
        # placing every leg of the proposal it names.
        self._proposals = list(proposals or [])
        self._executions = list(executions or [])
        self.holdings = dict(holdings or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._minted: dict[str, dict[str, Any]] = {}

    def calls_to(self, method: str) -> list[dict[str, Any]]:
        return [kwargs for name, kwargs in self.calls if name == method]

    @property
    def call_order(self) -> list[str]:
        return [name for name, _ in self.calls]

    async def validate_targets(
        self,
        *,
        selected_brokers: list[str],
        action: str,
        quantity: float,
        ticker: str,
        price: float | None,
        timeout: float = 15.0,
        progress_fn: Any = None,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        self.calls.append(
            (
                "validate_targets",
                {
                    "selected_brokers": list(selected_brokers),
                    "action": action,
                    "quantity": quantity,
                    "ticker": ticker,
                    "price": price,
                },
            )
        )
        validated = [b for b in selected_brokers if b not in self.preflight_failures]
        skipped = [
            (b, self.preflight_failures[b])
            for b in selected_brokers
            if b in self.preflight_failures
        ]
        for broker, reason in skipped:
            if progress_fn is not None:
                progress_fn(f"[preflight] ⚠ {broker}: {reason}")
        return validated, skipped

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
        self.calls.append(
            (
                "propose_order",
                {
                    "ticker": ticker,
                    "qty": qty,
                    "side": side,
                    "brokers": names,
                    "price": price,
                    "dry_run": dry_run,
                    "accounts": accounts,
                },
            )
        )
        scripted = self._proposals.pop(0) if self._proposals else None
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is None:
            accounts_by_broker = {
                b: list((accounts or {}).get(b) or ["primary"]) for b in names
            }
            scripted = {
                "proposal_id": f"p{len(self.calls_to('propose_order'))}",
                "estimated_usd": float(qty) * (price or 0.0),
                "brokers": names,
                "accounts_by_broker": accounts_by_broker,
                "leg_count": sum(len(a) for a in accounts_by_broker.values()),
                "skipped_brokers": [],
            }
        proposal = {
            "ticker": ticker,
            "side": side,
            "qty": qty,
            "price": price,
            "dry_run": dry_run,
            **scripted,
        }
        self._minted[proposal["proposal_id"]] = proposal
        return proposal

    async def execute_order(
        self,
        *,
        proposal_id: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(
            ("execute_order", {"proposal_id": proposal_id, "dry_run": dry_run})
        )
        scripted = self._executions.pop(0) if self._executions else None
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is not None:
            return scripted
        proposal = self._minted[proposal_id]
        legs = [
            {
                "broker": broker,
                "account_id": account_id,
                "ok": True,
                "dry_run": dry_run,
                "idempotency_key": f"{proposal_id}-{broker}-{account_id}",
                "reason": None,
                "detail": "dry-run ok" if dry_run else "placed",
            }
            for broker, account_ids in proposal["accounts_by_broker"].items()
            for account_id in account_ids
        ]
        return {
            "ticker": proposal["ticker"],
            "side": proposal["side"],
            "qty": proposal["qty"],
            "dry_run": dry_run,
            "results": legs,
            "success_count": len(legs),
            "failure_count": 0,
        }

    async def get_holdings(
        self,
        ticker: str | None = None,
        brokers: list[str] | str | None = None,
    ) -> dict[str, Any]:
        names = [brokers] if isinstance(brokers, str) else list(brokers or self.holdings)
        self.calls.append(("get_holdings", {"ticker": ticker, "brokers": names}))
        return {
            "ticker": ticker,
            "brokers": [
                {"broker": b, "ok": True, "holdings": self.holdings[b]}
                if b in self.holdings
                else {"broker": b, "ok": False, "error": f"no holdings scripted for {b}"}
                for b in names
            ],
        }

    async def read_holdings(self, broker: str, symbol: str) -> Any:
        self.calls.append(("read_holdings", {"broker": broker, "symbol": symbol}))
        return self.holdings.get(broker, {})

    async def record_rsa_trade(
        self,
        *,
        ticker: str,
        split_ratio: str,
        execution: dict[str, Any],
        expected_split_date: str | None = None,
        signal_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "record_rsa_trade",
                {
                    "ticker": ticker,
                    "split_ratio": split_ratio,
                    "execution": execution,
                    "expected_split_date": expected_split_date,
                    "signal_id": signal_id,
                },
            )
        )
        placed = [leg for leg in execution.get("results", []) if leg.get("ok")]
        return {"ok": True, "trade_id": 1, "position_count": len(placed)}
