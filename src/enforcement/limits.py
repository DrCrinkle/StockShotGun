from __future__ import annotations

import math

from enforcement import safety_settings
from enforcement.audit_log import AuditLog
from enforcement.errors import DailyLimitExceeded, GateError, PerOrderLimitExceeded
from enforcement.types import OrderIntent


def leg_usd(qty: float, price: float | None, ref_price: float | None = None) -> float | None:
    """Dollars of one leg: qty at the limit price, else at a market reference
    price; None when neither is known. The one rule every limit, the per-leg
    estimate, the settled-cash check and the audited fill amount use.
    """
    unit = price if price is not None else ref_price
    return None if unit is None else float(qty) * float(unit)


def estimate_usd(intent: OrderIntent, ref_price: float) -> float:
    """Estimated dollars across every target. For market orders the caller
    supplies a reference price (last quote); for limit orders intent.price is
    authoritative. The SAME estimate is passed to propose() so the per-day
    limit is consistent across propose and execute.
    """
    if not math.isfinite(intent.qty) or intent.qty <= 0:
        raise GateError('Quantity must be finite and positive')
    if intent.price is None and not intent.dry_run:
        raise GateError('Live orders require a limit price; a quote cannot bound a market order')
    if intent.price is not None and (not math.isfinite(intent.price) or intent.price <= 0):
        raise GateError('Limit price must be finite and positive')
    amount = (leg_usd(intent.qty, intent.price, ref_price) or 0.0) * len(intent.targets)
    if not math.isfinite(amount) or (amount <= 0 and not intent.dry_run):
        raise GateError('Order commitment is not a valid dollar amount')
    return amount


def check_per_order_limit(estimated: float) -> None:
    cap = safety_settings.max_order_usd()
    if estimated > cap:
        raise PerOrderLimitExceeded(
            f"order estimate ${estimated:.2f} exceeds per-order cap ${cap:.2f}"
        )


def check_daily_limit(estimated: float, audit: AuditLog, pending: dict[str, float] | None = None) -> None:
    cap = safety_settings.max_daily_usd()
    spent_today = audit.sum_executed_usd_today(pending)
    if spent_today + estimated > cap:
        raise DailyLimitExceeded(
            f"order estimate ${estimated:.2f} + today's executed "
            f"${spent_today:.2f} would exceed daily cap ${cap:.2f}"
        )
