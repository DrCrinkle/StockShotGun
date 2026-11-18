"""
Base infrastructure for broker integrations.

This module contains shared utilities, session management, and configuration
used across all broker implementations.

Free-threaded Python 3.14 Compatibility:
- All shared state is protected by threading.Lock for thread-safety
- Asyncio primitives remain for async coordination
"""

import httpx
import asyncio
import time
import logging
import threading
from collections import OrderedDict
from typing import Optional, Any
from brokers.registry import BROKERS as _REGISTRY


# Global HTTP client with connection pooling
http_client = httpx.AsyncClient(
    timeout=30.0,
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=100),
    http2=True,
)

RETRY_ATTEMPTS = 3
RETRY_DELAY = 1.0  # seconds


class RateLimiter:
    """Rate limiter for broker API calls with per-broker limits.

    Thread-safe for Free-threaded Python 3.14 (no-GIL).
    """

    def __init__(self):
        self.last_call_time = {}
        self._lock = threading.Lock()

    async def wait_if_needed(self, broker_name: str, calls_per_second: float | None = None):
        """Wait if necessary to respect per-broker rate limits."""
        if calls_per_second is None:
            calls_per_second = _REGISTRY[broker_name].rate_limit
        min_interval = 1.0 / calls_per_second

        with self._lock:
            current_time = time.time()
            last_call = self.last_call_time.get(broker_name, 0)
            time_since_last = current_time - last_call

            if time_since_last < min_interval:
                wait_time = min_interval - time_since_last
            else:
                wait_time = 0

            # Update the last call time before releasing lock
            self.last_call_time[broker_name] = current_time + wait_time

        if wait_time > 0:
            await asyncio.sleep(wait_time)


# Global rate limiter
rate_limiter = RateLimiter()


def broker_event(
    message: str,
    *,
    level: str = "info",
    logger: logging.Logger | None = None,
    exc: BaseException | None = None,
) -> None:
    """Emit broker messages to both logs and stdout."""
    active_logger = logger or logging.getLogger(__name__)
    log_fn = getattr(active_logger, level, active_logger.info)
    if exc is not None:
        log_fn(message, exc_info=exc)
    else:
        log_fn(message)
    print(message)


class APICache:
    """Simple in-memory LRU cache for API responses with TTL expiry.

    Backed by an OrderedDict so eviction is O(1) (pop the oldest entry)
    instead of O(n) (scanning every timestamp for the minimum). Reads move
    the key to the most-recently-used end, making eviction true LRU.

    Thread-safe for Free-threaded Python 3.14 (no-GIL).
    """

    def __init__(self, max_size=1000, ttl=300):  # 5 minutes TTL
        self.max_size = max_size
        self.ttl = ttl
        # key -> (value, timestamp); ordered oldest-used -> newest-used
        self._cache: "OrderedDict[str, tuple[Any, float]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        """Get cached value if not expired."""
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            value, timestamp = entry
            if time.time() - timestamp < self.ttl:
                self._cache.move_to_end(key)  # mark as most-recently-used
                return value
            # Expired, remove
            del self._cache[key]
            return None

    def set(self, key: str, value: Any):
        """Set cached value with timestamp, evicting the LRU entry if full."""
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = (value, time.time())
            if len(self._cache) > self.max_size:
                self._cache.popitem(last=False)  # evict least-recently-used


# Global API cache
api_cache = APICache()


async def retry_operation(operation, max_attempts=RETRY_ATTEMPTS, delay=RETRY_DELAY):
    """Retry an operation with exponential backoff."""
    last_exception = None

    for attempt in range(max_attempts):
        try:
            return await operation()
        except Exception as e:
            last_exception = e
            if attempt < max_attempts - 1:
                await asyncio.sleep(delay * (2**attempt))  # Exponential backoff
            continue

    if last_exception:
        raise last_exception
    else:
        raise Exception("Retry operation failed")


def normalize_qty(qty):
    """Return a whole-share quantity as an int, a fractional one as a float.

    Order quantities travel through the enforcement layer as floats —
    ``OrderIntent.qty`` is typed ``float`` so fractional-share brokers work — so
    a single whole share arrives at a broker as ``1.0``. Brokers that only accept
    whole shares reject or mangle that, and it reads wrong in logs.
    """
    try:
        f = float(qty)
    except (TypeError, ValueError):
        return qty
    return int(f) if f == int(f) else f


def format_qty(qty):
    """String form of a quantity with no spurious trailing ``.0``.

    Use for browser form fields and log lines: ``1.0`` becomes ``"1"`` while
    ``0.5`` stays ``"0.5"``.
    """
    return str(normalize_qty(qty))
