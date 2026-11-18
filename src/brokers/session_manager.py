"""One login per broker per process, and the three outcomes of trying.

A broker's session getter returns its payload, returns ``None`` when the
broker is not configured, or raises when the login itself failed. The manager
keeps those apart:

* no credentials (or a getter returning ``None``) -> ``get_session`` returns
  ``None`` and the broker is skipped; cached for the life of the process.
* login failed -> ``get_session`` raises ``BrokerLoginFailed``. The failure is
  remembered for ``LOGIN_RETRY_AFTER_S`` so the legs queued behind it do not
  each log in again (Robinhood sends a new device push per attempt); after
  that the next call tries again.
* ok -> the payload, cached for the life of the process.

Shared state is guarded by a ``threading.Lock`` (free-threaded Python 3.14);
a per-broker ``asyncio.Lock`` serialises the login itself.
"""

import asyncio
import logging
import threading
import time
from typing import Any, Callable

import interaction
from brokers import registry
from brokers.errors import BrokerLoginFailed

logger = logging.getLogger(__name__)

LOGIN_RETRY_AFTER_S = 60.0


class BrokerSessionManager:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        # session_key -> payload, None for a broker that is not configured.
        self.sessions: dict[str, Any] = {}
        # session_key -> (when it failed, the cause).
        self._failures: dict[str, tuple[float, BaseException]] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._lock = threading.Lock()
        self._clock = clock

    def _get_session_lock(self, broker_name: str) -> asyncio.Lock:
        with self._lock:
            if broker_name not in self._session_locks:
                self._session_locks[broker_name] = asyncio.Lock()
            return self._session_locks[broker_name]

    def peek(self, broker_name: str) -> Any:
        """The broker's session if one is already established, else ``None``.
        Never logs in."""
        spec = registry.get(broker_name)
        if spec is None:
            return None
        with self._lock:
            return self.sessions.get(spec.session_key)

    def _settled(self, broker_name: str, key: str) -> tuple[bool, Any]:
        """``(True, payload)`` when the outcome is already known; raises the
        remembered login failure while it is still fresh."""
        with self._lock:
            if key in self.sessions:
                return True, self.sessions[key]
            failure = self._failures.get(key)
        if failure is not None and self._clock() - failure[0] < LOGIN_RETRY_AFTER_S:
            raise BrokerLoginFailed(broker_name, failure[1])
        return False, None

    async def get_session(self, broker_name: str) -> Any:
        """The broker's session payload, ``None`` when it is not configured.

        Raises ``BrokerLoginFailed`` when the broker has credentials but the
        login failed, and ``InteractionRequired`` (never cached) when the login
        needs a human the process cannot reach.
        """
        spec = registry.get(broker_name)
        if spec is None:
            logger.warning("Unknown broker requested", extra={"broker": broker_name})
            print(f"⚠️  Unknown broker: {broker_name}")
            return None
        key = spec.session_key
        settled, payload = self._settled(broker_name, key)
        if settled:
            return payload

        async with self._get_session_lock(broker_name):
            settled, payload = self._settled(broker_name, key)
            if settled:
                return payload
            if spec.missing_credentials():
                payload = None
            else:
                login = registry.resolve_session_getter(broker_name)
                try:
                    payload = await login()
                except interaction.InteractionRequired:
                    raise
                except Exception as exc:
                    with self._lock:
                        self._failures[key] = (self._clock(), exc)
                    failure = BrokerLoginFailed(broker_name, exc)
                    print(f"✗ {failure}")
                    raise failure from exc
            with self._lock:
                self.sessions[key] = payload
                self._failures.pop(key, None)
            return payload

    async def initialize_selected_sessions(self, broker_names):
        """Log in to every named broker concurrently.

        A failed login is reported and leaves that broker without a session
        (its calls raise ``BrokerLoginFailed``); only ``InteractionRequired``
        aborts, because an unattended process cannot answer it for any broker.
        """
        if not broker_names:
            print("No brokers selected for initialization")
            return

        print(
            f"🔐 Initializing sessions for selected brokers: {', '.join(broker_names)}"
        )

        known = []
        for broker_name in broker_names:
            if registry.get(broker_name) is not None:
                known.append(broker_name)
            else:
                print(f"⚠️  Unknown broker: {broker_name}")

        results = await asyncio.gather(
            *(self.get_session(name) for name in known), return_exceptions=True
        )
        for broker_name, result in zip(known, results):
            if isinstance(result, interaction.InteractionRequired):
                raise result
            if isinstance(result, BaseException) and not isinstance(
                result, BrokerLoginFailed
            ):
                # get_session already printed a login failure; anything else
                # (a broken getter binding) has not been reported yet.
                print(f"✗ {broker_name} session could not be initialized: {result}")

        active_sessions = [
            name for name in broker_names if self.peek(name) is not None
        ]
        if active_sessions:
            print(
                f"✅ Selected broker sessions initialized: {', '.join(active_sessions)}"
            )
        else:
            print("⚠️  No broker sessions were successfully initialized")

    def cleanup(self):
        """Forget every session and login failure (safe to call repeatedly)."""
        with self._lock:
            self.sessions.clear()
            self._failures.clear()

    async def shutdown(self):
        """Close browser clients and the shared HTTP client (application exit only)."""
        with self._lock:
            session_items = list(self.sessions.items())

        for session_key, session in session_items:
            if not isinstance(session, dict):
                continue
            client = session.get("client")
            if client and hasattr(client, "__aexit__"):
                try:
                    await client.__aexit__(None, None, None)
                    logger.info("Closed browser client", extra={"broker": session_key})
                except Exception as e:
                    logger.warning(
                        "Error closing browser client",
                        extra={"broker": session_key},
                        exc_info=e,
                    )

        from .base import http_client

        try:
            await http_client.aclose()
        except Exception as e:
            logger.warning("Error closing shared HTTP client", exc_info=e)
            print(f"Warning: Error closing HTTP client: {e}")

        self.cleanup()


session_manager = BrokerSessionManager()
