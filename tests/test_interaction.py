"""The operator-prompt port: how a broker login asks for an MFA code or PIN."""

from __future__ import annotations

import asyncio
import builtins

import pytest

import interaction


@pytest.fixture(autouse=True)
def _restore():
    yield
    interaction.set_unattended(False)
    interaction.set_prompt_handler(None)


def test_unattended_ask_raises_with_the_prompt():
    interaction.set_unattended(True)
    with pytest.raises(interaction.InteractionRequired) as caught:
        asyncio.run(interaction.ask("Enter code: "))
    assert caught.value.prompt == "Enter code: "


def test_unattended_also_guards_sdk_input_calls():
    """Broker SDKs call input() themselves (robin_stocks MFA); unattended runs
    must refuse those too rather than block on stdin, and attended runs get
    the real input() back."""
    console_input = builtins.input
    interaction.set_unattended(True)
    with pytest.raises(interaction.InteractionRequired):
        builtins.input("SDK prompt: ")
    interaction.set_unattended(False)
    assert builtins.input is console_input


def test_installed_handler_answers():
    seen: list[str] = []

    async def modal(prompt: str) -> str:
        seen.append(prompt)
        return "123456"

    interaction.set_prompt_handler(modal)
    assert asyncio.run(interaction.ask("PIN: ")) == "123456"
    assert seen == ["PIN: "]


def test_non_interactive_cli_exits_7_when_a_login_needs_a_human(monkeypatch):
    """A login that needs a human under --non-interactive must surface as
    exit 7 (NON_INTERACTIVE_INPUT_REQUIRED), not as an auth failure (4)."""
    import main
    from brokers import session_manager
    from cli_runtime import ExitCode

    async def needs_a_human(brokers):
        await interaction.ask("Enter Firstrade PIN: ")

    monkeypatch.setattr(session_manager, "initialize_selected_sessions", needs_a_human)
    monkeypatch.setattr(
        "sys.argv",
        ["main.py", "--non-interactive", "--output", "json", "buy", "1", "TSLA", "--broker", "Fennel"],
    )
    monkeypatch.setenv("FENNEL_ACCESS_TOKEN", "x")
    assert main.main() == ExitCode.NON_INTERACTIVE_INPUT_REQUIRED
