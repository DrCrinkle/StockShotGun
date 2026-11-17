"""
StockShotGun broker integrations.

Broker identity and function bindings live in ``brokers.registry`` (the single
source of truth; ADR 0004) and are resolved lazily via ``importlib``, so
``import brokers`` never pulls in the individual broker SDKs.
"""

from brokers.base import BrokerConfig
from brokers.session_manager import session_manager

__all__ = ["BrokerConfig", "session_manager"]
