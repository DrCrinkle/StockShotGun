"""Where the store, state and log files resolve (`settings`).

A relative path would let the process working directory decide which live
database a real-money write lands in, so defaults are anchored to the project
root and `SSG_DB_PATH` must be absolute.
"""

from __future__ import annotations

import pytest

import settings
from settings import DEFAULT_STORE_PATH, PROJECT_ROOT, store_path as resolve_store_path


def test_unset_uses_the_project_rooted_default(monkeypatch):
    monkeypatch.delenv("SSG_DB_PATH", raising=False)
    assert resolve_store_path() == str(DEFAULT_STORE_PATH)


def test_absolute_value_is_used(monkeypatch, tmp_path):
    target = tmp_path / "automation.sqlite3"
    monkeypatch.setenv("SSG_DB_PATH", str(target))
    assert resolve_store_path() == str(target)


def test_relative_value_is_rejected(monkeypatch):
    monkeypatch.setenv("SSG_DB_PATH", "logs/automation.sqlite3")
    with pytest.raises(ValueError, match="absolute"):
        resolve_store_path()


def test_blank_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("SSG_DB_PATH", "   ")
    assert resolve_store_path() == str(DEFAULT_STORE_PATH)


def test_whitespace_is_stripped(monkeypatch, tmp_path):
    target = tmp_path / "automation.sqlite3"
    monkeypatch.setenv("SSG_DB_PATH", f"  {target}  ")
    assert resolve_store_path() == str(target)


def test_engine_fields_resolve_from_env(monkeypatch, tmp_path):
    """The dataclass defaults must be resolved per-instantiation, not frozen
    at import time — the router process reads the env var the plugin sets."""
    from execution.engine import ExecutionEngine

    target = tmp_path / "automation.sqlite3"
    monkeypatch.setenv("SSG_DB_PATH", str(target))
    engine = ExecutionEngine(
        broker_servers={},
        core=object(),  # type: ignore[arg-type]
        provider=object(),  # type: ignore[arg-type]
    )
    assert engine.store_path == str(target)


def test_engine_fields_keep_default_when_unset(monkeypatch):
    from execution.engine import ExecutionEngine

    monkeypatch.delenv("SSG_DB_PATH", raising=False)
    engine = ExecutionEngine(
        broker_servers={},
        core=object(),  # type: ignore[arg-type]
        provider=object(),  # type: ignore[arg-type]
    )
    assert engine.store_path == str(DEFAULT_STORE_PATH)


def test_explicit_argument_still_wins(monkeypatch, tmp_path):
    """An explicit path (CLI `--db-path`, tests pointing at a copy) must not
    be overridden by the env var."""
    from execution.engine import ExecutionEngine

    monkeypatch.setenv("SSG_DB_PATH", str(tmp_path / "env.sqlite3"))
    engine = ExecutionEngine(
        broker_servers={},
        core=object(),  # type: ignore[arg-type]
        provider=object(),  # type: ignore[arg-type]
        store_path="/tmp/explicit.sqlite3",
    )
    assert engine.store_path == "/tmp/explicit.sqlite3"


def test_unexpanded_placeholder_is_reported_as_such(monkeypatch):
    """An MCP manifest declaring env as {"SSG_DB_PATH": "${SSG_DB_PATH}"} passes
    the placeholder through verbatim when the variable is unset. That killed the
    plugin's router on first load; the error must name the real cause."""
    monkeypatch.setenv("SSG_DB_PATH", "${SSG_DB_PATH}")
    with pytest.raises(ValueError, match="unexpanded placeholder"):
        resolve_store_path()


def test_default_does_not_follow_the_working_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("SSG_DB_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_store_path() == str(PROJECT_ROOT / "logs" / "automation.sqlite3")


def test_state_and_log_dirs_anchor_relative_overrides(monkeypatch):
    monkeypatch.setenv("SSG_STATE_DIR", "var/state")
    monkeypatch.setenv("SSG_MCP_LOG_DIR", "var/mcp")
    assert settings.state_dir() == PROJECT_ROOT / "var" / "state"
    assert settings.mcp_log_dir() == PROJECT_ROOT / "var" / "mcp"
