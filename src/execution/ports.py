"""BrokerPort — the broker contract the engine depends on.

`InProcessBroker` (execution/in_process.py) and `SubprocessBrokerProxy`
(agentic/_subprocess.py) satisfy this protocol structurally. The engine
annotates its broker map as `dict[str, BrokerPort]`, so it depends on the
contract — not on whether a broker runs in-process or as an isolated
subprocess.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass
class PlaceResult:
    ok: bool
    broker: str
    account_id: str
    idempotency_key: str
    dry_run: bool
    reason: str | None = None
    detail: str | None = None
    fill_qty: float | None = None
    fill_price: float | None = None


@runtime_checkable
class BrokerPort(Protocol):
    """The four canonical per-broker operations the engine fans out across."""

    # True when `place_at_broker` can place on one named account. False is a
    # blind broker: its trade fn places the same order in every account on
    # the login, so it only takes a leg addressed to the blind placeholder.
    @property
    def account_scoped_trade(self) -> bool: ...

    async def health_check(self) -> dict[str, Any]: ...

    async def get_holdings_at_broker(self, ticker: str | None = None) -> Any: ...

    async def list_accounts_at_broker(self) -> list[str]: ...

    async def place_at_broker(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        price: float | None,
        account_id: str,
        dry_run: bool,
        confirmation_token: str,
    ) -> PlaceResult: ...
