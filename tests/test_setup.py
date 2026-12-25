"""`./stockshotgun setup`: a broker's guided flow replaces its prompts."""

from __future__ import annotations

import pytest
from dotenv import dotenv_values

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


@pytest.mark.parametrize(
    "password",
    ["plain", "ab #1", " padded ", "#lead", "'quoted'", "it's #1", "back\\slash #1", '"dq"'],
)
def test_a_saved_password_reads_back_exactly(monkeypatch, tmp_path, password):
    env_file = tmp_path / ".env"
    env_file.write_text("CHASE_PASS=old\nUNRELATED='keep me'\n")
    monkeypatch.setattr(settings, "ENV_FILE", env_file)
    typed = iter(["me", password])
    monkeypatch.setattr("builtins.input", lambda _text="": next(typed))

    setup.setup(["Chase"])

    saved = dotenv_values(env_file)
    assert saved["CHASE_PASS"] == password
    assert saved["UNRELATED"] == "keep me"


def test_a_password_the_file_cannot_hold_is_reported_not_saved_altered(
    monkeypatch, tmp_path, capsys
):
    env_file = tmp_path / ".env"
    env_file.write_text("CHASE_PASS=old\n")
    monkeypatch.setattr(settings, "ENV_FILE", env_file)
    typed = iter(["me", "x${HOME}y"])
    monkeypatch.setattr("builtins.input", lambda _text="": next(typed))

    setup.setup(["Chase"])

    assert dotenv_values(env_file)["CHASE_PASS"] == "old"
    out = capsys.readouterr().out
    assert "CHASE_PASS was not saved" in out
    assert "x${HOME}y" not in out
    assert not [line for line in out.splitlines() if "Services ready" in line and "Chase" in line]


def test_saving_never_changes_what_another_line_loads(monkeypatch, tmp_path, capsys):
    """An unclosed quote earlier in the file (an older setup could write one)
    would swallow every line up to the quotes of a newly quoted value."""
    env_file = tmp_path / ".env"
    before = "BROKEN='abc\nHEADLESS=true\nCHASE_PASS=old\nCHASE_USER=me\n"
    env_file.write_text(before)
    monkeypatch.setattr(settings, "ENV_FILE", env_file)
    typed = iter(["me", "ab #1"])
    monkeypatch.setattr("builtins.input", lambda _text="": next(typed))

    setup.setup(["Chase"])

    saved = dotenv_values(env_file)
    assert (saved["HEADLESS"], saved["CHASE_PASS"], saved["CHASE_USER"]) == ("true", "old", "me")
    assert "CHASE_PASS was not saved" in capsys.readouterr().out
