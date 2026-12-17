"""`./stockshotgun setup`: a broker's guided flow replaces its prompts."""

from __future__ import annotations

import pytest

import settings
import setup
from brokers import registry


def test_the_tastytrade_spec_names_its_guided_flow():
    assert registry.resolve_setup("TastyTrade") is not None
    assert registry.resolve_setup("Tradier") is None


def test_a_guided_flow_runs_instead_of_credential_prompts(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("UNRELATED=keep\n")
    monkeypatch.setattr(settings, "ENV_FILE", env_file)
    for var in ("TASTY_CLIENT_ID", "TASTY_CLIENT_SECRET", "TASTY_REFRESH_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    ran: list[str] = []

    def guided() -> bool:
        ran.append("TastyTrade")
        monkeypatch.setenv("TASTY_CLIENT_SECRET", "secret")
        monkeypatch.setenv("TASTY_REFRESH_TOKEN", "refresh")
        return True

    def no_prompt(_text: str = "") -> str:
        pytest.fail("a broker with a guided flow was prompted per credential")

    monkeypatch.setattr(
        registry, "resolve_setup", lambda name: guided if name == "TastyTrade" else None
    )
    monkeypatch.setattr("builtins.input", no_prompt)

    setup.setup(["TastyTrade"])

    assert ran == ["TastyTrade"]
    saved = env_file.read_text()
    assert "TASTY_REFRESH_TOKEN=refresh" in saved
    assert "UNRELATED=keep" in saved


def test_a_broker_counted_as_configured_still_names_its_unset_optional_credentials(
    monkeypatch, capsys
):
    """Fidelity's login credentials are optional (the saved jar is what makes it
    configured), so "Credentials found" alone hid that they were never set."""
    monkeypatch.delenv("FIDELITY_USER", raising=False)
    monkeypatch.delenv("FIDELITY_PASS", raising=False)

    assert setup._report_missing(registry.get("Fidelity")) is True
    out = capsys.readouterr().out
    assert "Fidelity: optional credentials not set" in out
    assert "Username" in out and "Password" in out

    monkeypatch.setenv("FIDELITY_USER", "u")
    monkeypatch.setenv("FIDELITY_PASS", "p")
    setup._report_missing(registry.get("Fidelity"))
    assert "optional credentials not set" not in capsys.readouterr().out
