from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from enforcement import safety_settings
from enforcement.errors import CircuitOpen


@dataclass
class _BrokerState:
    consecutive_errors: int = 0
    opened_at: float | None = None
    last_reason: str | None = None
    last_error_ts: float | None = None


class CircuitBreaker:
    """Per-broker consecutive-error counter with cooldown.

    State is in-process and shared by every leg the engine dispatches; a
    per-broker MCP process run on its own owns its own instance. A session
    drawdown gate (ISC-43) is enforced elsewhere — this class only handles
    per-broker error streaks.
    """

    def __init__(
        self,
        threshold: int | None = None,
        cooldown_seconds: float | None = None,
    ):
        self.threshold = (
            threshold if threshold is not None else safety_settings.circuit_threshold()
        )
        self.cooldown = (
            cooldown_seconds
            if cooldown_seconds is not None
            else safety_settings.circuit_cooldown_seconds()
        )
        self._lock = threading.Lock()
        self._states: dict[str, _BrokerState] = {}

    def _state(self, broker: str) -> _BrokerState:
        s = self._states.get(broker)
        if s is None:
            s = _BrokerState()
            self._states[broker] = s
        return s

    def check(self, broker: str) -> None:
        """Raise CircuitOpen if the broker is currently open AND cooldown
        has not elapsed. If cooldown has elapsed, transition to half-open by
        resetting consecutive_errors so the next call is a probe.
        """
        with self._lock:
            s = self._state(broker)
            if s.opened_at is None:
                return
            elapsed = time.time() - s.opened_at
            if elapsed < self.cooldown:
                raise CircuitOpen(
                    f"broker {broker} circuit open ({s.last_reason or 'errors'}); "
                    f"cooldown remaining {self.cooldown - elapsed:.0f}s"
                )
            s.opened_at = None
            s.consecutive_errors = 0
            s.last_reason = None

    def is_open(self, broker: str) -> bool:
        """Whether the broker's breaker has tripped (cooldown not considered:
        `check` is what lets a probe through once it has elapsed)."""
        with self._lock:
            state = self._states.get(broker)
            return state is not None and state.opened_at is not None

    def record_success(self, broker: str) -> None:
        with self._lock:
            s = self._state(broker)
            s.consecutive_errors = 0
            s.opened_at = None
            s.last_reason = None

    def record_failure(self, broker: str, reason: str) -> None:
        with self._lock:
            s = self._state(broker)
            s.consecutive_errors += 1
            s.last_error_ts = time.time()
            s.last_reason = reason
            if s.consecutive_errors >= self.threshold and s.opened_at is None:
                s.opened_at = time.time()

    def history(self, broker: str) -> dict[str, int | float | None]:
        with self._lock:
            state = self._state(broker)
            return {'consecutive_errors': state.consecutive_errors, 'last_error_ts': state.last_error_ts}

    def reset_all(self) -> None:
        with self._lock:
            self._states.clear()

    def force_reset(self, broker: str) -> None:
        """Operator-only reset (ISA ISC-43); agents must not call it. No
        command exposes it yet."""
        with self._lock:
            self._states.pop(broker, None)
