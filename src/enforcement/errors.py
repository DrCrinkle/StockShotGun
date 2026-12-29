from __future__ import annotations


class GateError(Exception):
    """Base class for enforcement-layer rejections.

    Subclasses MUST set a stable `reason` code (snake_case) — agents, logs,
    and tests key off this string. Never include credentials in the message.
    Surfaces map a rejection to their own vocabulary (the CLI: exit code 2).
    """

    reason: str = "gate_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class IntentMismatch(GateError):
    reason = "intent_mismatch"


class TokenInvalid(GateError):
    reason = "token_invalid"


class TokenExpired(GateError):
    reason = "token_expired"


class TokenAlreadyUsed(GateError):
    reason = "token_already_used"


class PerOrderLimitExceeded(GateError):
    reason = "per_order_limit_exceeded"


class DailyLimitExceeded(GateError):
    reason = "daily_limit_exceeded"


class FrozenTicker(GateError):
    reason = "frozen_ticker"


class CircuitOpen(GateError):
    reason = "circuit_open"


class ReconciliationDivergence(GateError):
    reason = "reconciliation_divergence"


class LiveOrderRequiresConfirmation(GateError):
    reason = "live_order_requires_confirmation"


class AuditChainBroken(GateError):
    reason = "audit_chain_broken"


class MalformedSafetySetting(GateError):
    reason = "malformed_safety_setting"
