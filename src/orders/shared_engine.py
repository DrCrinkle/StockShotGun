"""The one `ExecutionEngine` a CLI or TUI process runs its orders through,
and the broker sessions it runs them on."""

from __future__ import annotations

import asyncio
from typing import Any

from brokers import session_manager
from execution.engine import ExecutionEngine

_engine: ExecutionEngine | None = None
_engine_lock = asyncio.Lock()


async def get_engine() -> ExecutionEngine:
    """Built on first use, so a command that never trades or reads holdings
    never resolves a broker module."""
    global _engine
    async with _engine_lock:
        if _engine is None:
            _engine = ExecutionEngine.from_all_brokers()
        return _engine


async def init_live_sessions(brokers: list[str]) -> Any:
    """Log in to `brokers` before an order run reads their accounts. Looked
    up per call, not bound once, so the session manager stays the single
    owner of that entry point."""
    return await session_manager.initialize_selected_sessions(brokers)


async def shutdown_sessions() -> None:
    """Close every broker session, inside the loop that opened them, and
    forget them, so nothing later reuses a closed client.

    The shared HTTP client binds its connection pool to the loop that first
    used it; closing it from another loop (a second `asyncio.run`) can raise
    "Event loop is closed" and leak connections. Every surface (CLI, agent
    CLI, TUI) awaits this in its own loop before that loop ends."""
    try:
        await session_manager.shutdown()
    finally:
        session_manager.cleanup()
