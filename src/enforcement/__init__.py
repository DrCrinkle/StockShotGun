"""Shared safety enforcement library for StockShotGun.

Every order-placing code path — CLI, TUI, router MCP, per-broker MCPs — runs
through the ExecutionEngine, which calls `EnforcementCore.propose_order` before any live
broker call.
This is the single source of truth for: dollar limits, dry-run defaults,
intent-binding confirmation tokens, idempotency keys, reconciliation, the
corporate-action freeze list, circuit breakers, settled-cash/PDT checks,
and the tamper-evident audit log.

Code enforces safety. Prompts do not.
"""

from __future__ import annotations

from enforcement.audit_log import AuditLog
from enforcement.errors import (
    CircuitOpen,
    DailyLimitExceeded,
    FrozenTicker,
    GateError,
    IntentMismatch,
    LiveOrderRequiresConfirmation,
    PerOrderLimitExceeded,
    TokenAlreadyUsed,
    TokenExpired,
)
from enforcement.gate import EnforcementCore
from enforcement.intent import idempotency_key
from enforcement.propose_execute import ProposalStore
from enforcement.types import (
    AccountStatusProvider,
    BrokerAccount,
    LegProposal,
    OrderIntent,
    OrderSide,
)

__all__ = [
    "AccountStatusProvider",
    "AuditLog",
    "BrokerAccount",
    "CircuitOpen",
    "DailyLimitExceeded",
    "EnforcementCore",
    "FrozenTicker",
    "GateError",
    "IntentMismatch",
    "LegProposal",
    "LiveOrderRequiresConfirmation",
    "OrderIntent",
    "OrderSide",
    "PerOrderLimitExceeded",
    "ProposalStore",
    "TokenAlreadyUsed",
    "TokenExpired",
    "idempotency_key",
]
