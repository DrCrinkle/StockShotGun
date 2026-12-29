"""
StockShotGun broker integrations.

Broker identity and function bindings live in ``brokers.registry`` (the single
source of truth; ADR 0004) and are resolved lazily via ``importlib``, so
``import brokers`` never pulls in the individual broker SDKs.
"""

# Every broker reads its credentials from the environment; importing settings
# loads .env first, for any entrypoint that reaches a broker module.
import settings  # noqa: F401
from brokers.session_manager import session_manager

__all__ = ["session_manager"]
