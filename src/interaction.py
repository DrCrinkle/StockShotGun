"""How broker code asks the operator for something: an MFA code, a PIN, CAPTCHA text.

Broker modules call `await ask(prompt)` and never know which surface is running.
The surface decides once per process how a question is answered:

- console (default): read stdin on a worker thread;
- TUI: `set_prompt_handler` installs the modal dialog;
- unattended (`--non-interactive`, MCP servers): `set_unattended(True)` makes
  every question raise `InteractionRequired`, including `input()` calls made
  inside third-party broker SDKs. An MCP server must be unattended: its stdin
  carries the protocol, so a stray `input()` would consume protocol bytes.
"""

from __future__ import annotations

import asyncio
import builtins
from typing import Awaitable, Callable

PromptHandler = Callable[[str], Awaitable[str]]

_console_input = builtins.input
_unattended = False
_handler: PromptHandler | None = None


class InteractionRequired(Exception):
    """A broker needs a human answer, but this run cannot ask one."""

    def __init__(self, prompt: str):
        super().__init__(
            f"Interactive input required but this run is unattended: {prompt!r}"
        )
        self.prompt = prompt


def _guarded_input(prompt: object = "") -> str:
    if _unattended:
        raise InteractionRequired(str(prompt))
    return _console_input(prompt)


def set_unattended(on: bool) -> None:
    global _unattended
    _unattended = on
    builtins.input = _guarded_input if on else _console_input


def set_prompt_handler(handler: PromptHandler | None) -> None:
    """Route `ask` through `handler` (the TUI modal); `None` restores the console."""
    global _handler
    _handler = handler


async def ask(prompt: str = "") -> str:
    if _unattended:
        raise InteractionRequired(prompt)
    if _handler is not None:
        return await _handler(prompt)
    return await asyncio.to_thread(_console_input, prompt)
