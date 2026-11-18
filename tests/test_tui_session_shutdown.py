"""The TUI closes its broker sessions inside its own event loop.

The sessions' browser clients and the shared HTTP client belong to the loop
that opened them; closing them from a fresh `asyncio.run` after that loop
closed can raise "Event loop is closed" and leak connections.
"""

from __future__ import annotations

import asyncio

import urwid

from tui import app


def test_run_tui_shuts_sessions_down_in_its_loop_before_closing_it(monkeypatch):
    seen: list[tuple[asyncio.AbstractEventLoop, bool]] = []

    async def shutdown_sessions() -> None:
        loop = asyncio.get_running_loop()
        seen.append((loop, loop.is_closed()))

    monkeypatch.setattr(app, "shutdown_sessions", shutdown_sessions)
    # Quit at once: no terminal is drawn.
    monkeypatch.setattr(urwid.MainLoop, "run", lambda self: None)

    app.run_tui()

    assert len(seen) == 1
    loop, closed_while_running = seen[0]
    assert closed_while_running is False
    assert loop.is_closed()  # the TUI's loop, closed after the shutdown
