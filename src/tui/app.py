"""Main TUI application with run_tui() function.

Orders go through the same submission flow as the CLI (`orders.submission`);
this module only collects them and renders what became of them.
"""

import math
import sys
import urwid
import asyncio
import traceback
from collections.abc import Callable, Hashable

import interaction
import settings
from brokers import registry, session_manager
from execution.in_process import BrokerUnavailable, load_broker
from orders.shared_engine import get_engine, init_live_sessions, shutdown_sessions
from orders.submission import Order, OrderRefused, submit_orders
from tui import broker_status
from tui.config import PALETTE
from tui.holdings_view import HoldingsView
from tui.input_handler import tui_input_handler
from tui.response_handler import ResponseWriter
from tui.widgets import EditWithCallback, ResponseBox


def redirect_broker_sdk_outputs(stream) -> list[Callable[[], None]]:
    """Point every enabled broker SDK that prints to a stream of its own at
    `stream`; returns the calls that put each one back. A broker that fails
    to load, however its import fails, is left out: the engine decides that
    through the same `load_broker`, holds it unavailable, and never runs its
    SDK, so there is no output of its to redirect."""
    restores = []
    for spec in registry.enabled_specs():
        if isinstance(load_broker(spec), BrokerUnavailable):
            continue
        redirect = registry.resolve_redirect_output(spec.name)
        if redirect is not None:
            restores.append(redirect(stream))
    return restores


def run_tui():
    orders = []
    broker_statuses: dict[str, str] = {}
    current_order = {
        "action": "buy",
        "quantity": None,
        "ticker": None,
        "price": None,
        "selected_brokers": [],
    }

    def create_main_menu():
        body = [urwid.Text("Brokers:"), urwid.Divider()]

        def toggle_buy_sell(button):
            current_order["action"] = (
                "sell" if current_order["action"] == "buy" else "buy"
            )
            button.set_label(current_order["action"].capitalize())

        for c in registry.enabled_names():
            checkbox = urwid.CheckBox(c)
            urwid.connect_signal(checkbox, "change", broker_toggle)
            body.append(urwid.AttrMap(checkbox, None, focus_map="reversed"))

        buy_sell_button = urwid.Button("Buy", on_press=toggle_buy_sell)
        body.append(urwid.AttrMap(buy_sell_button, None, focus_map="reversed"))

        body.append(
            EditWithCallback(
                ("editcp", "Ticker Symbol: "),
                "",
                align="left",
                wrap="clip",
                multiline=False,
                allow_tab=False,
                on_change=edit_ticker,
            )
        )
        body.append(
            EditWithCallback(
                ("editcp", "Quantity: "),
                "",
                align="left",
                wrap="clip",
                multiline=False,
                allow_tab=False,
                on_change=edit_quantity,
            )
        )
        body.append(
            EditWithCallback(
                ("editcp", "Limit Price (optional): "),
                "",
                align="left",
                wrap="clip",
                multiline=False,
                allow_tab=False,
                on_change=edit_price,
            )
        )
        body.append(urwid.Button("Add Order", on_press=add_order))
        body.append(
            urwid.Button(
                "Submit All Orders",
                on_press=start_submission,
            )
        )
        body.append(
            urwid.Button(
                "View Holdings",
                on_press=lambda button: asyncio.create_task(
                    show_holdings_screen(button)
                ),
            )
        )
        body.append(
            urwid.Button(
                "Auth Browsers",
                on_press=lambda button: asyncio.create_task(
                    auth_browser_brokers(button)
                ),
            )
        )
        body.append(urwid.Button("View Queued Orders", on_press=show_queued_orders))
        body.append(urwid.Button("Exit", on_press=exit_program))

        return urwid.ListBox(urwid.SimpleFocusListWalker(body))

    def broker_toggle(checkbox, state):
        broker = checkbox.get_label()
        selected = current_order["selected_brokers"]
        if state:
            selected.append(broker) if broker not in selected else None
        else:
            selected.remove(broker) if broker in selected else None
        update_order_summary()

    def edit_ticker(edit, content):
        current_order["ticker"] = content.upper()
        update_order_summary()

    def edit_quantity(edit, content):
        try:
            current_order["quantity"] = int(content)
        except ValueError:
            current_order["quantity"] = None
        update_order_summary()

    def edit_price(edit, content):
        try:
            price = float(content) if content.strip() else None
        except ValueError:
            price = math.nan
        current_order["price"] = price if price is None or (math.isfinite(price) and price > 0) else "invalid"
        update_order_summary()

    def exit_program(button):
        raise urwid.ExitMainLoop()

    def add_order(button):
        if not current_order["selected_brokers"]:
            response_box.add_response("No brokers selected!")
            return
        if current_order["price"] == "invalid":
            response_box.add_response("Invalid limit: enter a positive price or clear the field for market.")
            return
        if not (current_order["ticker"] or "").strip() or (current_order["quantity"] or 0) <= 0:
            response_box.add_response(
                "Please fill in all order details (Ticker, Quantity)!"
            )
            return

        orders.append(current_order.copy())
        response_box.add_response(f"Order added. Total orders: {len(orders)}")
        reset_current_order()
        update_order_summary()

    def reset_current_order():
        current_order.update(
            {
                "action": "buy",
                "quantity": None,
                "ticker": None,
                "price": None,
                "selected_brokers": [],
            }
        )

        for widget in main.body:
            base = widget.base_widget
            if isinstance(base, urwid.CheckBox):
                base.set_state(False)
            elif isinstance(base, EditWithCallback):
                base.set_edit_text("")
            elif isinstance(base, urwid.Button) and base.label in ["Buy", "Sell"]:
                base.set_label("Buy")

    def update_order_summary():
        display_price = current_order["price"]
        if display_price is None:
            display_price = "market"
        summary = (
            "Current order:\n"
            f"Action: {current_order['action']}\n"
            f"Ticker: {current_order['ticker']}\n"
            f"Quantity: {current_order['quantity']}\n"
            f"Price: {display_price}\n"
            f"Brokers: {', '.join(current_order['selected_brokers'])}\n\n"
            f"Total orders: {len(orders)}"
        )
        order_summary.set_text(summary)

    def update_broker_status_text():
        if not broker_statuses:
            broker_status_text.set_text("Broker Status: idle")
            return

        by_state: dict[str, list[str]] = {state: [] for state in broker_status.STATES}
        for broker, state in broker_statuses.items():
            by_state[state].append(broker)

        counts = " ".join(f"{state}:{len(by_state[state])}" for state in broker_status.STATES)
        markup: list[str | tuple[Hashable, str]] = [
            ("status_label", f"Broker Status ({counts})")
        ]
        for state in broker_status.STATES:
            if by_state[state]:
                markup.append(("status_label", " | "))
                markup.append(
                    (f"status_{state}", f"{state}: {', '.join(sorted(by_state[state]))}")
                )
        broker_status_text.set_text(markup)

    def show_broker_states(states):
        broker_statuses.clear()
        broker_statuses.update(states)
        update_broker_status_text()

    submitting = False

    def start_submission(button):
        nonlocal submitting, orders
        if submitting:
            response_box.add_response("Batch in progress. New orders remain queued.")
            return
        if not orders:
            response_box.add_response("No orders to submit!")
            return
        # Detach at click time, not when the scheduled task first runs.
        submitting = True
        batch, orders = orders, []
        update_order_summary()
        asyncio.create_task(submit_all_orders(batch))

    async def submit_all_orders(batch):
        nonlocal submitting
        started = False

        def before_execute(outcome):
            nonlocal started
            started = True

        def on_executed(outcome):
            show_broker_states(broker_status.advance(broker_statuses, [outcome]))

        try:
            response_box.add_separator("Submitting Orders")
            response_box.add_response(f"Submitting {len(batch)} orders...")
            show_broker_states(broker_status.queued(b for o in batch for b in o["selected_brokers"]))
            submitted = [
                Order(
                    action=order["action"],
                    quantity=order["quantity"],
                    ticker=order["ticker"],
                    price=order["price"],
                    brokers=tuple(order["selected_brokers"]),
                )
                for order in batch
            ]
            submission = await submit_orders(
                submitted,
                engine=await get_engine(),
                init_sessions=init_live_sessions,
                store_path=settings.store_path(),
                dry_run=False,
                emit=response_box.add_response,
                # Interactive: a rejected order is shown and the rest still run.
                stop_on_rejection=False,
                before_execute=before_execute,
                on_executed=on_executed,
            )
        except OrderRefused as refused:
            show_broker_states(broker_status.settle(broker_statuses))
            response_box.add_response(
                f"✗ {refused.order.label} rejected by enforcement gate: {refused.cause}",
                force_redraw=True,
            )
            # A refusal comes before anything executes, so the rest are unsent.
            unsent = [o for o, sent in zip(batch, submitted) if sent is not refused.order]
            if unsent:
                orders[:0] = unsent
                response_box.add_response(
                    f"Nothing was placed. Other orders still queued from this batch: {len(unsent)}; "
                    "press Submit All Orders to send them.",
                    force_redraw=True,
                )
        except Exception as e:
            show_broker_states(broker_status.settle(broker_statuses))
            response_box.add_response(f"✗ Error processing orders: {str(e)}")
            traceback.print_exc()
            if not started:
                orders[:0] = batch
            else:
                response_box.add_response("Dispatch started. Reconcile broker orders before re-entering this batch.")
        else:
            show_broker_states(
                broker_status.settle(broker_status.advance(broker_statuses, submission.outcomes))
            )
            if not submission.proposed:
                response_box.add_response(
                    "All brokers failed pre-flight validation or account discovery; nothing to execute",
                    force_redraw=True,
                )
            else:
                results = submission.results()
                summary_parts = [f"✅ {results['successful']} succeeded"]
                if results["failed"] > 0:
                    summary_parts.append(f"❌ {results['failed']} failed")
                if results["skipped"] > 0:
                    summary_parts.append(f"⚠️ {results['skipped']} skipped")
                response_box.add_separator()
                response_box.add_response(
                    f"🎯 Total Results: {', '.join(summary_parts)}", force_redraw=True
                )

        finally:
            submitting = False
            update_order_summary()

    async def show_holdings_screen(button):
        selected_brokers = current_order["selected_brokers"]
        if not selected_brokers:
            response_box.add_response("Please select a broker first!")
            return

        ticker_filter = current_order.get("ticker")
        # One broker at a time, so a login that asks the operator something
        # never shares the prompt with another broker's.
        holdings_by_broker = {}
        for broker in selected_brokers:
            response_box.add_response(f"Fetching {broker} holdings...")
            loop.draw_screen()
            try:
                engine = await get_engine()
                holdings_by_broker[broker] = await engine.read_holdings(broker, ticker_filter)
            except Exception as e:
                # A broker that could not be read is said so, never shown as
                # holding nothing.
                response_box.add_response(f"Error checking {broker} holdings: {e}")
                loop.draw_screen()

        if not holdings_by_broker:
            return

        try:
            holdings_view, key_handler = create_holdings_screen(holdings_by_broker)
            frame.body = holdings_view

            original_unhandled_input = loop.unhandled_input

            def handle_input(key):
                if not key_handler(key) and original_unhandled_input:
                    original_unhandled_input(key)

            loop.unhandled_input = handle_input
            loop.draw_screen()

        except Exception as e:
            response_box.add_response(f"Error checking holdings: {str(e)}")
            loop.draw_screen()

    async def auth_browser_brokers(button):
        """Pre-authenticate selected browser-based brokers.

        The per-broker decision lives in `tui.broker_auth.authenticate_broker`
        so it can be tested without urwid; this closure only selects, loops and
        renders.
        """
        from tui.broker_auth import (
            interactive_auth_brokers,
            FAILED,
            READY,
            log_in_and_authenticate,
        )

        selected = current_order["selected_brokers"]
        auth_brokers = interactive_auth_brokers()
        browser_brokers = [b for b in auth_brokers if b in selected]

        if not browser_brokers:
            response_box.add_response(
                "No browser brokers selected. Select "
                f"{', '.join(auth_brokers)} first.",
                force_redraw=True,
            )
            return

        def show_progress(text):
            response_box.add_response(text)
            loop.draw_screen()

        authed = []
        failed = []

        for broker_name in browser_brokers:
            status, message = await log_in_and_authenticate(
                broker_name, session_manager.get_session, progress=show_progress
            )
            if message:
                response_box.add_response(message)
            if status == READY:
                authed.append(broker_name)
            elif status == FAILED:
                failed.append(broker_name)

        if authed:
            response_box.add_response(
                f"Browser auth complete: {', '.join(authed)}", force_redraw=True
            )
        if failed:
            response_box.add_response(
                f"Browser auth failed: {', '.join(failed)}", force_redraw=True
            )
        if not authed and not failed:
            response_box.add_response(
                "No browser brokers configured.", force_redraw=True
            )

    def show_queued_orders(button):
        if not orders:
            response_box.add_response("No orders queued!")
            return

        queued_orders_view, key_handler = create_queued_orders_screen()
        frame.body = queued_orders_view

        original_unhandled_input = loop.unhandled_input

        def handle_input(key):
            if not key_handler(key) and original_unhandled_input:
                original_unhandled_input(key)

        loop.unhandled_input = handle_input
        loop.draw_screen()

    def create_queued_orders_screen():
        body = [
            urwid.Text(("reversed", f"Queued Orders ({len(orders)} total)")),
            urwid.Divider(),
        ]

        for idx, order in enumerate(orders, 1):
            order_type = order["action"].upper()
            ticker = order["ticker"]
            quantity = order["quantity"]
            price = f"${order['price']}" if order["price"] else "Market"
            brokers = ", ".join(order["selected_brokers"])

            order_text = [
                urwid.Text(("reversed", f"Order #{idx}")),
                urwid.Text(f"  Action: {order_type}"),
                urwid.Text(f"  Ticker: {ticker}"),
                urwid.Text(f"  Quantity: {quantity}"),
                urwid.Text(f"  Price: {price}"),
                urwid.Text(f"  Brokers: {brokers}"),
                urwid.Divider(),
            ]
            body.extend(order_text)

        def handle_key(key):
            match key:
                case "esc" | "q" | "b":
                    show_main_screen()
                    return True
                case "c":
                    if orders:
                        orders.clear()
                        update_order_summary()
                        show_main_screen()
                        response_box.add_response("All orders cleared!")
                    return True
                case _:
                    return False

        body.extend(
            [
                urwid.AttrMap(
                    urwid.Button(
                        "Clear All Orders", on_press=lambda btn: handle_key("c")
                    ),
                    None,
                    focus_map="reversed",
                ),
                urwid.Divider(),
                urwid.AttrMap(
                    urwid.Button("Back to Main Menu", on_press=show_main_screen),
                    None,
                    focus_map="reversed",
                ),
            ]
        )

        listbox = urwid.ListBox(urwid.SimpleFocusListWalker(body))
        return (
            urwid.Frame(
                listbox,
                footer=urwid.Text("ESC/Q/B: Back | C: Clear All Orders"),
                focus_part="body",
            ),
            handle_key,
        )

    def create_holdings_screen(holdings_by_broker):
        holdings_view = HoldingsView(holdings_by_broker)
        text_widget = urwid.Text("")

        def update_display():
            text_widget.set_text(holdings_view.get_current_holdings_text())

        def handle_key(key):
            match key:
                case "left" | "h":
                    holdings_view.prev_account()
                    update_display()
                    return True
                case "right" | "l":
                    holdings_view.next_account()
                    update_display()
                    return True
                case "esc" | "q" | "b":
                    show_main_screen()
                    return True
                case _:
                    return False

        body = [
            urwid.Text("← Use Left/Right Arrow Keys to Navigate Accounts →"),
            urwid.Divider(),
            text_widget,
            urwid.Divider(),
            urwid.AttrMap(
                urwid.Button("Back to Main Menu", on_press=show_main_screen),
                None,
                focus_map="reversed",
            ),
        ]

        update_display()

        listbox = urwid.ListBox(urwid.SimpleFocusListWalker(body))
        return (
            urwid.Frame(
                listbox,
                footer=urwid.Text("ESC/Q/B: Back to Main Menu"),
                focus_part="body",
            ),
            handle_key,
        )

    def default_input_handler(key):
        if response_box.in_focus_mode:
            return response_box.focus_keypress(key)
        if key in ("q", "Q"):
            raise urwid.ExitMainLoop()
        if key in ("v", "V"):
            level = response_writer.cycle_verbosity()
            response_box.add_response(f"Log verbosity set to: {level}")
            return True
        if key in ("l", "L"):
            response_box.enter_focus_mode()
            return True
        return False

    def show_main_screen(button=None):
        reset_current_order()
        frame.body = urwid.Padding(main, left=2, right=2)
        loop.unhandled_input = default_input_handler
        loop.draw_screen()

    response_box = ResponseBox(max_responses=100, height=15)
    instruction_text = urwid.Text(
        "Add orders and submit them all at once! (V: log verbosity, L: focus log)"
    )
    broker_status_text = urwid.Text("Broker Status: idle")
    order_summary = urwid.Text("")
    main = create_main_menu()

    frame = urwid.Frame(
        body=urwid.Padding(main, left=2, right=2),
        footer=urwid.Pile(
            [
                response_box,
                urwid.Divider(),
                urwid.Padding(instruction_text, left=2, right=2),
                urwid.Divider(),
                urwid.Padding(broker_status_text, left=2, right=2),
                urwid.Divider(),
                urwid.Padding(order_summary, left=2, right=2),
            ]
        ),
    )

    original_stdout = sys.stdout
    original_stderr = sys.stderr
    response_writer = ResponseWriter(response_box.add_response)
    sys.stdout = response_writer
    sys.stderr = response_writer
    restore_sdk_outputs = redirect_broker_sdk_outputs(response_writer)

    event_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(event_loop)

    loop = urwid.MainLoop(
        frame,
        palette=PALETTE,
        event_loop=urwid.AsyncioEventLoop(loop=event_loop),
        unhandled_input=default_input_handler,
    )

    response_box.set_loop(loop)

    tui_input_handler.set_loop(loop)
    interaction.set_prompt_handler(tui_input_handler.async_prompt)

    # Override urwid's exception handler AFTER loop.run() installs it.
    # urwid's default _exception_handler calls loop.stop() on ANY exception from
    # ANY asyncio callback, which kills the TUI if a single broker task raises.
    # For a multi-broker app with concurrent browser automation, we need to be
    # more resilient: only stop on ExitMainLoop (intentional quit).
    urwid_event_loop = loop.event_loop

    def _resilient_exception_handler(aloop, context):
        exc = context.get("exception")
        if isinstance(exc, urwid.ExitMainLoop):
            aloop.stop()
            if urwid_event_loop._idle_asyncio_handle:
                urwid_event_loop._idle_asyncio_handle.cancel()
                urwid_event_loop._idle_asyncio_handle = None
        elif exc:
            # Log but don't stop - broker errors shouldn't crash the TUI
            response_box.add_response(f"Background error: {exc}")
        else:
            aloop.default_exception_handler(context)

    # Monkey-patch urwid's run to install our handler after urwid sets its own
    def _run_with_handler():
        event_loop.set_exception_handler(_resilient_exception_handler)
        event_loop.run_forever()
        if urwid_event_loop._exc:
            exc = urwid_event_loop._exc
            urwid_event_loop._exc = None
            raise exc.with_traceback(exc.__traceback__)

    urwid_event_loop.run = _run_with_handler

    try:
        loop.run()
    finally:
        interaction.set_prompt_handler(None)

        sys.stdout = original_stdout
        sys.stderr = original_stderr
        for restore in restore_sdk_outputs:
            restore()
        try:
            # The sessions' browser clients and the shared HTTP client belong
            # to this loop, so they close in it, before it closes.
            event_loop.run_until_complete(shutdown_sessions())
        finally:
            event_loop.close()
            asyncio.set_event_loop(None)
