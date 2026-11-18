"""BrokerPort — the broker contract the engine depends on — and the typed
results an execution produces.

`InProcessBroker` (execution/in_process.py) and `SubprocessBrokerProxy`
(agentic/_subprocess.py) satisfy this protocol structurally. The engine
annotates its broker map as `dict[str, BrokerPort]`, so it depends on the
contract — not on whether a broker runs in-process or as an isolated
subprocess.

Results stay typed inside the process; each transport (the MCP tools, the
agent CLI, the order-submission flow) serializes them once with `as_dict`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class PlaceResult:
    """What became of one leg (one broker account) of an order."""

    broker: str
    account_id: str
    ok: bool
    dry_run: bool
    idempotency_key: str
    reason: str | None = None
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExecutionResult:
    """What became of executing one proposal: its legs, or why none ran."""

    proposal_id: str
    dry_run: bool
    ticker: str | None = None
    side: str | None = None
    qty: float | None = None
    legs: tuple[PlaceResult, ...] = ()
    # Set when the proposal was refused before any leg ran.
    rejection_reason: str | None = None
    rejection_detail: str | None = None

    @classmethod
    def rejected(
        cls, proposal_id: str, dry_run: bool, reason: str, detail: str
    ) -> "ExecutionResult":
        return cls(
            proposal_id=proposal_id,
            dry_run=dry_run,
            rejection_reason=reason,
            rejection_detail=detail,
        )

    @property
    def is_rejected(self) -> bool:
        return self.rejection_reason is not None

    @property
    def success_count(self) -> int:
        return sum(1 for leg in self.legs if leg.ok)

    @property
    def failure_count(self) -> int:
        return len(self.legs) - self.success_count

    def as_dict(self) -> dict[str, Any]:
        if self.is_rejected:
            return {
                "proposal_id": self.proposal_id,
                "dry_run": self.dry_run,
                "results": [],
                "success_count": 0,
                "failure_count": 0,
                "rejected": True,
                "reason": self.rejection_reason,
                "detail": self.rejection_detail,
            }
        return {
            "ticker": self.ticker,
            "side": self.side,
            "qty": self.qty,
            "dry_run": self.dry_run,
            "results": [leg.as_dict() for leg in self.legs],
            "success_count": self.success_count,
            "failure_count": self.failure_count,
        }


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
