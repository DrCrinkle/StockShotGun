"""The safety settings the gate enforces, read strictly.

`settings.env_number` falls back to the default on a malformed value, which
suits a convenience setting. A safety cap must not: `SSG_MAX_ORDER_USD=5OO`
silently becoming the $500 default, or `nan` making every comparison false,
is a cap the operator believes is set and is not. A malformed safety setting
raises instead, and `EnforcementCore.from_default_paths` reads them all, so a
misconfigured process fails when it starts rather than at its first order.
"""

from __future__ import annotations

import math
import os

from enforcement.errors import MalformedSafetySetting

DEFAULT_MAX_ORDER_USD = 500.0
DEFAULT_MAX_DAILY_USD = 2000.0
DEFAULT_CONSECUTIVE_ERROR_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 600.0


def _number(name: str, default: float, *, integer: bool, minimum: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < minimum:
        kind = "an integer" if integer else "a finite number"
        raise MalformedSafetySetting(
            f"{name}={raw!r} is not a valid safety setting: it must be {kind} "
            f">= {minimum:g}. Fix or unset it (unset means {default:g})."
        )
    return value


def max_order_usd() -> float:
    return _number("SSG_MAX_ORDER_USD", DEFAULT_MAX_ORDER_USD, integer=False, minimum=0)


def max_daily_usd() -> float:
    return _number("SSG_MAX_DAILY_USD", DEFAULT_MAX_DAILY_USD, integer=False, minimum=0)


def circuit_threshold() -> int:
    return int(
        _number(
            "SSG_CIRCUIT_THRESHOLD", DEFAULT_CONSECUTIVE_ERROR_THRESHOLD, integer=True, minimum=1
        )
    )


def circuit_cooldown_seconds() -> float:
    return _number("SSG_CIRCUIT_COOLDOWN_S", DEFAULT_COOLDOWN_SECONDS, integer=False, minimum=0)


def proposal_ttl_seconds() -> float:
    return _number('SSG_PROPOSAL_TTL_S', 300, integer=True, minimum=1)


def reconciliation_epsilon() -> float:
    return _number('SSG_RECONCILIATION_EPSILON', 0, integer=False, minimum=0)


def trip_percentage(name: str) -> float | None:
    if not os.getenv(name, '').strip():
        return None
    value = _number(name, 0, integer=False, minimum=0)
    if value <= 0 or value > 100:
        raise MalformedSafetySetting(f'{name} must be in (0, 100]')
    return value


def check_all() -> None:
    """Read every safety setting, raising on the first malformed one."""
    max_order_usd()
    max_daily_usd()
    circuit_threshold()
    circuit_cooldown_seconds()
    proposal_ttl_seconds()
    reconciliation_epsilon()
    trip_percentage('SSG_MAX_FILL_DEVIATION_PCT')
    trip_percentage('SSG_MAX_DRAWDOWN_PCT')
