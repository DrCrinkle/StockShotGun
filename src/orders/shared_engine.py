"""The one `ExecutionEngine` a CLI or TUI process runs its orders through."""

from __future__ import annotations

import asyncio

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
