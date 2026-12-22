"""The one `ExecutionEngine` a CLI or TUI process runs its orders through,
and the broker sessions it runs them on."""

from __future__ import annotations

import asyncio
from typing import Any

from brokers import registry, session_manager
from execution.engine import ExecutionEngine
from interaction import InteractionRequired

_engine: ExecutionEngine | None = None
_engine_lock = asyncio.Lock()


def live_engine() -> ExecutionEngine:
    """Production composition root shared by CLI, TUI and agent surfaces."""
    import settings
    from functools import partial
    from orders.rsa_reader import ledger_quantities

    engine = ExecutionEngine.from_all_brokers()
    engine.ledger_lookup = partial(ledger_quantities, settings.store_path())
    return engine


async def get_engine() -> ExecutionEngine:
    """Built on first use, so a command that never trades or reads holdings
    never resolves a broker module."""
    global _engine
    async with _engine_lock:
        if _engine is None:
            _engine = live_engine()
        return _engine


async def init_live_sessions(brokers: list[str]) -> Any:
    """Log in to `brokers` before an order run reads their accounts. Looked
    up per call, not bound once, so the session manager stays the single
    owner of that entry point."""
    return await session_manager.initialize_selected_sessions(brokers)


async def configured_brokers(brokers: list[str]) -> set[str]:
    """The `brokers` that are configured: each is a broker the registry
    enables and has a session, or has credentials whose login failed
    (configured, but down for now). A broker whose session is None has
    nothing to log in with; a name the registry does not enable (a broker
    removed since a source was recorded) is not configured and is not
    logged in to.

    Logs in to each enabled one, as an order run would. `InteractionRequired`
    (a login needing a human an unattended run cannot reach) propagates; any
    other error counts the broker as configured, so it stays owed rather
    than being given up on a fault that may pass.
    """
    enabled = set(registry.enabled_names())
    known = [name for name in brokers if name in enabled]
    results = await asyncio.gather(
        *(session_manager.get_session(name) for name in known), return_exceptions=True
    )
    configured: set[str] = set()
    for name, result in zip(known, results):
        if isinstance(result, InteractionRequired):
            raise result
        if isinstance(result, BaseException) or result is not None:
            configured.add(name)
    return configured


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
