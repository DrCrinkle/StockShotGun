"""Input handling and modal dialogs for the TUI."""

import asyncio
from collections import deque
import urwid
from tui.config import MODAL_WIDTH, MODAL_HEIGHT


class TUIInputHandler:
    """Handles input prompts within the TUI by showing modal dialogs."""

    def __init__(self):
        self.loop = None
        self._pending_requests = deque()
        self._active_request = None
        self._modal_widget = None
        self.input_edit = None

    def set_loop(self, loop):
        self.loop = loop

    async def async_prompt(self, prompt_text):
        """Show the modal input dialog and await what the user enters.

        Awaits a Future that the modal's submit/cancel callback resolves, so
        the event loop keeps running normally (no re-entrant `_run_once()`).
        """
        future = asyncio.get_running_loop().create_future()
        self._pending_requests.append((prompt_text, future))
        if self._active_request is None:
            self._show_next_prompt()
        return await future

    def _show_next_prompt(self):
        """Create and display the input modal dialog."""
        loop = self.loop
        if loop is None or self._active_request is not None or not self._pending_requests:
            return

        prompt_text, future = self._pending_requests.popleft()
        self._active_request = (prompt_text, future)

        self.input_edit = urwid.Edit("")

        dialog_content = [
            urwid.Text(("header", "Input Required"), align="center"),
            urwid.Divider(),
            urwid.Text(prompt_text.strip()),
            urwid.Divider(),
            urwid.AttrMap(self.input_edit, "editcp"),
            urwid.Divider(),
            urwid.Columns(
                [
                    (
                        1,
                        urwid.Button(
                            "Submit (Enter)", on_press=lambda btn: self._submit_input()
                        ),
                    ),
                    (
                        1,
                        urwid.Button(
                            "Cancel (Esc)", on_press=lambda btn: self._cancel_input()
                        ),
                    ),
                ],
                dividechars=2,
            ),
        ]

        dialog = urwid.LineBox(
            urwid.Filler(urwid.Pile(dialog_content), valign="middle"),
            title=" User Input Required ",
        )

        self._modal_widget = urwid.Overlay(
            dialog,
            loop.widget,
            align="center",
            width=MODAL_WIDTH,
            valign="middle",
            height=MODAL_HEIGHT,
        )

        self.original_widget = loop.widget
        loop.widget = self._modal_widget

        self.original_unhandled_input = loop.unhandled_input
        loop.unhandled_input = self._handle_modal_input

        loop.draw_screen()

    def _handle_modal_input(self, key):
        """Handle input events in the modal dialog."""
        loop = self.loop
        if loop is None:
            return False

        if key == "enter":
            self._submit_input()
            return True
        elif key == "esc":
            self._cancel_input()
            return True
        else:
            size = loop.screen.get_cols_rows()
            self.input_edit.keypress(size, key)
            loop.draw_screen()
            return True

    def _submit_input(self):
        """Handle input submission - resolves the pending future."""
        result = self.input_edit.edit_text
        self._finish_active_request(result)

    def _cancel_input(self):
        """Handle input cancellation - resolves with empty string."""
        self._finish_active_request("")

    def _finish_active_request(self, result):
        active_request = self._active_request
        if active_request is None:
            return

        _, future = active_request
        self._close_modal()
        self._active_request = None
        if not future.done():
            future.set_result(result)
        if self._pending_requests:
            self._show_next_prompt()

    def _close_modal(self):
        """Close the modal dialog and restore original widget."""
        loop = self.loop
        if loop and hasattr(self, "original_widget"):
            loop.widget = self.original_widget
            loop.unhandled_input = self.original_unhandled_input
            loop.draw_screen()
        self._modal_widget = None
        self.input_edit = None


tui_input_handler = TUIInputHandler()
