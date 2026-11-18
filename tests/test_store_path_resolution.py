"""Where the store, state and log files resolve (`settings`).

A relative path would let the process working directory decide which live
database a real-money write lands in, so defaults are anchored to the project
root and `SSG_DB_PATH` must be absolute.
"""

from __future__ import annotations

import pytest

import settings
from settings import DEFAULT_STORE_PATH, PROJECT_ROOT, store_path as resolve_store_path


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


def test_rsa_tools_store_resolves_from_env(monkeypatch, tmp_path):
    """The default must be resolved per instance, not frozen at import time:
    the router process reads the env var the plugin sets."""
    from agentic.router.rsa_tools import RsaTools

    target = tmp_path / "automation.sqlite3"
    monkeypatch.setenv("SSG_DB_PATH", str(target))
    assert RsaTools(engine=object()).store_path == str(target)


def test_rsa_tools_store_keeps_default_when_unset(monkeypatch):
    from agentic.router.rsa_tools import RsaTools

    monkeypatch.delenv("SSG_DB_PATH", raising=False)
    assert RsaTools(engine=object()).store_path == str(DEFAULT_STORE_PATH)


def test_explicit_argument_still_wins(monkeypatch, tmp_path):
    """An explicit path (tests pointing at a copy) must not be overridden by
    the env var."""
    from agentic.router.rsa_tools import RsaTools

    monkeypatch.setenv("SSG_DB_PATH", str(tmp_path / "env.sqlite3"))
    tools = RsaTools(engine=object(), store_path="/tmp/explicit.sqlite3")
    assert tools.store_path == "/tmp/explicit.sqlite3"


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


def test_the_gate_and_the_backfill_script_read_one_audit_log_path(monkeypatch, tmp_path):
    import importlib.util
    import sys

    from enforcement.gate import EnforcementCore

    monkeypatch.setenv("SSG_STATE_DIR", str(tmp_path / "state"))
    spec = importlib.util.spec_from_file_location(
        "backfill_for_audit_path", PROJECT_ROOT / "scripts" / "backfill_rsa_ledger.py"
    )
    assert spec and spec.loader
    backfill = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up by name while it executes.
    monkeypatch.setitem(sys.modules, spec.name, backfill)
    spec.loader.exec_module(backfill)

    assert settings.audit_log_path() == tmp_path / "state" / "audit.jsonl"
    assert EnforcementCore.from_default_paths().audit.path == settings.audit_log_path()
    parsed = backfill._parse_args(["--date", "2026-08-28"])
    assert parsed.audit == str(settings.audit_log_path())
