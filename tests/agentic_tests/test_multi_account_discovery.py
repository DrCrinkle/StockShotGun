"""Multi-account discovery — `session_manager_accounts` reads cached
account_ids from the broker's session dict so per-broker fan-out hits every
real account (Robinhood IRA + taxable, Fennel's multi-account, etc.) rather
than collapsing to a single "primary" leg.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from brokers import registry
from brokers.session_manager import session_manager
from execution.in_process import (
    InProcessBroker,
    build_broker_mcp_spec,
    make_session_accounts_fn,
    session_manager_accounts,
)
from harness import make_core


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The session manager's payload cache, keyed by registry session_key."""
    cache: dict[str, Any] = {}
    monkeypatch.setattr(session_manager, "sessions", cache)
    return cache


def _key(broker: str) -> str:
    spec = registry.get(broker)
    assert spec is not None
    return spec.session_key


def test_session_manager_accounts_returns_primary_when_no_session(sessions):
    assert asyncio.run(session_manager_accounts("Fennel")) == ["primary"]


def test_session_manager_accounts_reads_account_ids_from_session(sessions):
    sessions[_key("Fennel")] = {
        "token": "fake",
        "account_ids": ["acct-001", "acct-002", "acct-003"],
    }
    accounts = asyncio.run(session_manager_accounts("Fennel"))
    assert accounts == ["acct-001", "acct-002", "acct-003"]


def test_session_manager_accounts_handles_empty_account_ids(sessions):
    sessions[_key("Fennel")] = {"token": "fake", "account_ids": []}
    assert asyncio.run(session_manager_accounts("Fennel")) == ["primary"]


def test_session_manager_accounts_handles_session_without_account_ids_field(sessions):
    """Brokers that don't cache account_ids (yet) fall back gracefully."""
    sessions[_key("Tradier")] = {"token": "fake"}
    assert asyncio.run(session_manager_accounts("Tradier")) == ["primary"]


def test_session_manager_accounts_unknown_broker_returns_primary(sessions):
    assert asyncio.run(session_manager_accounts("NotARealBroker")) == ["primary"]


def test_make_session_accounts_fn_rereads_the_session_on_every_call(sessions):
    """An account added at the broker shows up on the next call, no restart."""
    sessions[_key("Fennel")] = {"account_ids": ["fennel-1", "fennel-2"]}
    fennel_fn = make_session_accounts_fn("Fennel")
    assert asyncio.run(fennel_fn()) == ["fennel-1", "fennel-2"]
    sessions[_key("Fennel")] = {"account_ids": ["fennel-1"]}
    assert asyncio.run(fennel_fn()) == ["fennel-1"]


def _discovered_accounts(broker: str, tmp_path) -> list[str]:
    spec = registry.get(broker)
    assert spec is not None
    server = InProcessBroker(build_broker_mcp_spec(spec), core=make_core(tmp_path))
    return asyncio.run(server.list_accounts_at_broker())


def test_a_multi_account_broker_reports_one_leg_per_session_account(sessions, tmp_path):
    """Fennel is multi_account: discovery yields one leg PER session account,
    so propose_order's leg count and USD estimate cover every account (the
    old single "primary" leg undercounted enforcement)."""
    sessions[_key("Fennel")] = {"account_ids": ["primary-fennel", "ira-fennel"]}
    assert _discovered_accounts("Fennel", tmp_path) == ["primary-fennel", "ira-fennel"]


def test_a_single_account_broker_reports_one_primary_leg(sessions, tmp_path):
    """A broker that is not multi_account is one leg even when its session
    caches several account ids; its trade fn handles the accounts itself."""
    single = next(s for s in registry.enabled_specs() if not s.multi_account)
    sessions[single.session_key] = {"account_ids": ["a-1", "a-2"]}
    assert _discovered_accounts(single.name, tmp_path) == ["primary"]
