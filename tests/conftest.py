from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import Any

import pytest

# Set before test collection imports settings or starts a child process.
os.environ['PYTHON_DOTENV_DISABLED'] = '1'


@pytest.fixture(autouse=True)
def _offline_mcp(request, monkeypatch, tmp_path):
    if 'agentic_tests' not in request.path.parts:
        return
    for key in ('SSG_STATE_DIR', 'SSG_MCP_LOG_DIR'):
        monkeypatch.setenv(key, str(tmp_path))

    def guard(original):
        def checked(sock, address, *args, **kwargs):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                raise RuntimeError('offline MCP tests cannot connect to network addresses')
            return original(sock, address, *args, **kwargs)
        return checked

    for method in ('connect', 'connect_ex'):
        monkeypatch.setattr(socket.socket, method, guard(getattr(socket.socket, method)))


@pytest.fixture(autouse=True)
def _isolated_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Every order run writes the RSA ledger for a placed buy. A test that
    names no store must land in its own temp file, never the project's
    default database."""
    monkeypatch.setenv("SSG_DB_PATH", str(tmp_path / "automation.sqlite3"))


@pytest.fixture(autouse=True)
def _no_broker_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may reach a live broker. Importing `settings` loads the real
    `.env`, so every broker credential is blanked here; a blank value also
    keeps a child process's own `.env` load from refilling it (dotenv never
    overrides a variable that is already set). Tests that need a broker
    configured set their own fake values after this runs."""
    from brokers import registry

    for spec in registry.all_specs():
        for credential in spec.credentials:
            monkeypatch.setenv(credential.env, "")


@pytest.fixture(autouse=True)
def _no_live_finra(monkeypatch: pytest.MonkeyPatch) -> None:
    """The signals scan always includes the FINRA source. Tests that don't
    inject a FINRA fetcher must never reach api.finra.org, so the real fetch
    fails loudly instead. Sources fail independently, so a Nasdaq-only test
    still sees its own signals."""
    from rsa_domain.signals import finra

    async def _blocked(*args, **kwargs):
        raise RuntimeError("live FINRA fetch disabled in tests")

    monkeypatch.setattr(finra, "fetch_daily_list", _blocked)


@pytest.fixture(autouse=True)
def _no_live_nasdaq(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same guard for the Nasdaq splits calendar (api.nasdaq.com)."""
    from rsa_domain.signals import nasdaq

    async def _blocked(*args, **kwargs):
        raise RuntimeError("live Nasdaq fetch disabled in tests")

    monkeypatch.setattr(nasdaq, "fetch_splits_calendar", _blocked)


@pytest.fixture(autouse=True)
def _no_live_edgar(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same guard for SEC EDGAR: no test may reach efts.sec.gov or sec.gov
    unless it explicitly restores the real functions (test_signals_edgar)."""
    from rsa_domain.signals import edgar

    async def _blocked(*args, **kwargs):
        raise RuntimeError("live EDGAR fetch disabled in tests")

    monkeypatch.setattr(edgar, "fetch_split_filings", _blocked)
    monkeypatch.setattr(edgar, "resolve_cik", _blocked)


@pytest.fixture
def broker_sessions(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The session each broker call receives, keyed by broker name, as if the
    broker had already logged in. A broker with no entry has no session (the
    call wrapper skips it). Lifecycle itself is tested in test_session_manager."""
    from brokers.session_manager import session_manager

    sessions: dict[str, Any] = {}

    async def get_session(broker_name: str) -> Any:
        return sessions.get(broker_name)

    monkeypatch.setattr(session_manager, "get_session", get_session)
    return sessions
