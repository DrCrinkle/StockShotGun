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


def test_submit_owns_only_the_queue_at_click_and_never_downgrades_a_bad_limit(monkeypatch):
    from engine_fake import FakeEngine

    engine = FakeEngine()
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def get_engine():
        return engine

    async def initialize(names):
        waiting.set()
        await resume.wait()

    async def drive(loop):
        widgets = [w.base_widget for w in loop.widget.body.original_widget.body]
        broker = next(w for w in widgets if isinstance(w, urwid.CheckBox) and w.label == 'Tradier')
        ticker, quantity, price = [w for w in widgets if isinstance(w, urwid.Edit)]
        buttons = {w.label: w for w in widgets if isinstance(w, urwid.Button)}

        def add(symbol, limit):
            broker.set_state(True)
            for field, value in ((ticker, symbol), (quantity, '1'), (price, limit)):
                field.set_edit_text('')
                for char in value:
                    field.keypress((60,), char)
            buttons['Add Order'].keypress((60,), 'enter')

        def submit():
            buttons['Submit All Orders'].keypress((60,), 'enter')

        for invalid in ('12..5', '0', '-2', 'nan', 'inf'):
            add('BAD', invalid)
        add('AAA', '12.5')
        submit()
        await asyncio.wait_for(waiting.wait(), 2)
        submit()
        await asyncio.sleep(0)  # deliver the second click while initialization is blocked
        add('BBB', '')
        resume.set()
        await asyncio.sleep(0)
        submitted = lambda: [(p['ticker'], p['price']) for p in engine.calls_to('propose_order')]
        assert submitted() == [('AAA', 12.5)]
        submit()
        await asyncio.sleep(0)
        assert submitted() == [('AAA', 12.5), ('BBB', None)]
        assert len(engine.calls_to('execute_order')) == 2

    monkeypatch.setattr(app, 'get_engine', get_engine)
    monkeypatch.setattr(app, 'init_live_sessions', initialize)
    monkeypatch.setattr(app, 'redirect_broker_sdk_outputs', lambda stream: [])
    monkeypatch.setattr(urwid.MainLoop, 'draw_screen', lambda self: None)
    monkeypatch.setattr(urwid.MainLoop, 'run', lambda self: asyncio.get_event_loop().run_until_complete(drive(self)))
    app.run_tui()


def test_refused_order_leaves_the_rest_of_the_batch_queued(monkeypatch):
    from enforcement import GateError
    from engine_fake import FakeEngine

    engine = FakeEngine(proposals=[None, GateError('no limit price')])
    said: list[str] = []

    async def get_engine():
        return engine

    async def initialize(names):
        pass

    async def drive(loop):
        widgets = [w.base_widget for w in loop.widget.body.original_widget.body]
        broker = next(w for w in widgets if isinstance(w, urwid.CheckBox) and w.label == 'Tradier')
        ticker, quantity, price = [w for w in widgets if isinstance(w, urwid.Edit)]
        buttons = {w.label: w for w in widgets if isinstance(w, urwid.Button)}
        for symbol in ('AAA', 'BAD', 'CCC'):
            broker.set_state(True)
            for field, value in ((ticker, symbol), (quantity, '1'), (price, '5')):
                field.set_edit_text('')
                for char in value:
                    field.keypress((60,), char)
            buttons['Add Order'].keypress((60,), 'enter')
        for _ in range(2):
            buttons['Submit All Orders'].keypress((60,), 'enter')
            await asyncio.sleep(0.05)

    add_response = app.ResponseBox.add_response
    monkeypatch.setattr(app.ResponseBox, 'add_response',
                        lambda self, text, *a, **k: (said.append(text), add_response(self, text, *a, **k))[1])
    monkeypatch.setattr(app, 'get_engine', get_engine)
    monkeypatch.setattr(app, 'init_live_sessions', initialize)
    monkeypatch.setattr(app, 'redirect_broker_sdk_outputs', lambda stream: [])
    monkeypatch.setattr(urwid.MainLoop, 'draw_screen', lambda self: None)
    monkeypatch.setattr(urwid.MainLoop, 'run', lambda self: asyncio.get_event_loop().run_until_complete(drive(self)))
    app.run_tui()

    # Refused at BAD: nothing executes, and the second Submit sends only the rest.
    assert [p['ticker'] for p in engine.calls_to('propose_order')] == ['AAA', 'BAD', 'AAA', 'CCC']
    assert len(engine.calls_to('execute_order')) == 2
    assert any('still queued from this batch: 2' in line for line in said)
