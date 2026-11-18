"""Builders shared by tests that drive the enforcement core and the engine.

Plain functions rather than fixtures so unittest.TestCase classes can use
them too.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agentic.router.rsa_tools import RsaTools
from enforcement import AuditLog, EnforcementCore, ProposalStore
from enforcement.circuit_breaker import CircuitBreaker
from execution.engine import ExecutionEngine
from execution.in_process import BrokerMCPSpec


def make_core(
    directory: Path,
    *,
    threshold: int = 3,
    cooldown_seconds: float = 10.0,
    proposal_ttl_seconds: float = 60.0,
) -> EnforcementCore:
    """An EnforcementCore whose proposal store and audit log live in
    `directory`, with explicit breaker settings so no SSG_* env var leaks in."""
    return EnforcementCore(
        proposal_store=ProposalStore(directory / "proposals.sqlite"),
        audit=AuditLog(directory / "audit.jsonl"),
        breaker=CircuitBreaker(threshold=threshold, cooldown_seconds=cooldown_seconds),
        proposal_ttl_seconds=proposal_ttl_seconds,
    )


def rsa_router(
    *,
    store_path: str | None = None,
    signal_sources: Any = None,
    edgar_fetcher: Any = None,
    **engine_fields: Any,
) -> RsaTools:
    """The router's RSA tools over an `ExecutionEngine(**engine_fields)`; the
    engine itself is `.engine`."""
    return RsaTools(
        ExecutionEngine(**engine_fields),
        **({"store_path": store_path} if store_path is not None else {}),
        signal_sources=signal_sources,
        edgar_fetcher=edgar_fetcher,
    )


def holdings_spec(
    name: str, qty_map: dict[str, float], *, account_scoped_trade: bool = False
) -> BrokerMCPSpec:
    """A broker holding `qty_map` (symbol -> shares) in one account, "acc1",
    in the shape every real broker returns: {account_id: [position, ...]}.
    Trades always succeed. `account_scoped_trade=True` simulates a broker like
    Fennel whose trade fn takes the leg's account_id, and whose account
    discovery reports "acc1"."""

    async def fake_trade(side, qty, ticker, price, account_id=None):
        return True

    async def accounts():
        return ["acc1"]

    async def fake_holdings(ticker=None):
        return {
            "acc1": [
                {"symbol": sym, "quantity": qty}
                for sym, qty in qty_map.items()
                if ticker is None or sym == ticker
            ]
        }

    return BrokerMCPSpec(
        name=name,
        trade_fn=fake_trade,
        holdings_fn=fake_holdings,
        account_scoped_trade=account_scoped_trade,
        **({"list_accounts_fn": accounts} if account_scoped_trade else {}),
    )
