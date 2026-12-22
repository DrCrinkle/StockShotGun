from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from execution.in_process import ResolvedBroker, InProcessBroker
from brokers.registry import enabled_names
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from agentic.router._server import build_router_fastmcp_server
from enforcement import (
    EnforcementCore,
)
from harness import fake_broker, make_core

EXPECTED_ROUTER_TOOLS = {
    "list_brokers",
    "get_holdings",
    "propose_order",
    "execute_order",
    "place_order",
    "get_rsa_trade",
    "run_sweep",
    "sell_arrived",
    "record_rsa_trade",
    "recap_ingest",
    "scan_signals",
    "dismiss_signal",
    "promote_signal",
    "scan_split_filings",
    "find_split_filings",
    "dismiss_edgar_lead",
}


def _fake_broker(name: str, trade_log: list[Any]) -> ResolvedBroker:
    async def fake_trade(side: str, qty: float, ticker: str, price: float | None) -> Any:
        trade_log.append((name, side, qty, ticker, price))
        return True

    async def fake_holdings(ticker: str | None = None) -> Any:
        return {ticker or "ALL": 100.0}

    return fake_broker(name, trade_fn=fake_trade, holdings_fn=fake_holdings)


@pytest.fixture
def core(tmp_path: Path) -> EnforcementCore:
    return make_core(tmp_path)


@pytest.fixture
def fake_router(core: EnforcementCore) -> tuple[ExecutionEngine, list[Any]]:
    log: list[Any] = []
    specs = [_fake_broker("FakeA", log), _fake_broker("FakeB", log), _fake_broker("FakeC", log)]
    servers = {s.name: InProcessBroker(s, core=core) for s in specs}
    router = ExecutionEngine(
        broker_servers=servers,
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    return router, log


def test_fastmcp_admission_defaults_expiry_and_caps(fake_router, monkeypatch):
    import time
    import json
    from agentic._subprocess import _extract_dict
    from mcp.server.fastmcp.exceptions import ToolError

    router, calls = fake_router
    app = build_router_fastmcp_server(router)
    order = dict(ticker='TEST', qty=1, price=501, side='buy', brokers=['FakeA'])
    monkeypatch.setenv('SSG_MAX_ORDER_USD', '500')

    async def holdings(ticker=None):
        return {'account': [{'symbol': 'TEST', 'quantity': 1, 'access_token': 'redaction-fixture'}]}

    from dataclasses import replace
    port = router.broker_servers['FakeA']
    monkeypatch.setattr(port, 'broker', replace(port.broker, holdings_fn=holdings))

    async def exercise():
        with pytest.raises(ToolError, match='per-order'):
            await app.call_tool('propose_order', dict(order, dry_run=False))
        order['price'] = 5
        with pytest.raises(ToolError, match='unknown broker'):
            await app.call_tool('propose_order', dict(order, brokers=['all'], dry_run=False))
        data = _extract_dict(await app.call_tool('get_holdings', {'brokers': ['FakeA']}))
        assert 'redaction-fixture' not in json.dumps(data) and data['brokers'][0]['ok']
        assert _extract_dict(await app.call_tool('place_order', order))['dry_run'] is True
        plan = _extract_dict(await app.call_tool('propose_order', dict(order, dry_run=False)))
        args = {'proposal_id': plan['proposal_id']}
        omitted = _extract_dict(await app.call_tool('execute_order', args))
        assert omitted.get('reason') == 'dry_run_mismatch'
        monkeypatch.setattr(time, 'time', lambda: plan['valid_until_ts'] + 1)
        expired = _extract_dict(await app.call_tool('execute_order', dict(args, dry_run=False)))
        assert expired['results'][0]['reason'] == 'token_expired'

    asyncio.run(exercise())
    assert calls == []


def test_router_lists_all_brokers(fake_router):
    router, _ = fake_router
    out = asyncio.run(router.list_brokers())
    assert out["count"] == 3
    names = {b["broker"] for b in out["brokers"]}
    assert names == {"FakeA", "FakeB", "FakeC"}


def test_router_get_holdings_fans_out(fake_router):
    router, _ = fake_router
    out = asyncio.run(router.get_holdings(ticker="TSLA"))
    assert out["ticker"] == "TSLA"
    assert len(out["brokers"]) == 3
    assert all(b["ok"] for b in out["brokers"])


def test_router_get_holdings_subset(fake_router):
    router, _ = fake_router
    out = asyncio.run(router.get_holdings(brokers=["FakeA", "FakeC"]))
    names = [b["broker"] for b in out["brokers"]]
    assert names == ["FakeA", "FakeC"]


def test_router_unknown_broker_rejected(fake_router):
    router, _ = fake_router
    with pytest.raises(Exception):
        asyncio.run(router.get_holdings(brokers=["NotARealBroker"]))


def test_router_propose_then_execute_dry_run(fake_router):
    router, trade_log = fake_router
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            brokers=["FakeA", "FakeB"],
            price=5.0,
            dry_run=True,
        )
    )
    assert proposal["proposal_id"]
    assert proposal["estimated_usd"] == 10.0 * 5.0 * 2  # 2 brokers
    assert set(proposal["brokers"]) == {"FakeA", "FakeB"}

    result = asyncio.run(
        router.execute_order(
            proposal_id=proposal["proposal_id"],
            dry_run=True,
        )
    ).as_dict()
    assert result["success_count"] == 2
    assert result["failure_count"] == 0
    assert all(r["ok"] for r in result["results"])
    # Dry-run must NOT hit broker SDKs
    assert trade_log == []


def test_router_propose_then_execute_live(fake_router):
    router, trade_log = fake_router
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=2.0,
            side="buy",
            brokers=["FakeA", "FakeB"],
            price=5.0,
            dry_run=False,
        )
    )
    result = asyncio.run(
        router.execute_order(
            proposal_id=proposal["proposal_id"],
            dry_run=False,
        )
    ).as_dict()
    assert result["success_count"] == 2
    # Each broker SDK invoked exactly once
    broker_calls = {entry[0] for entry in trade_log}
    assert broker_calls == {"FakeA", "FakeB"}


def test_router_live_place_order_without_token_rejected(fake_router):
    router, _ = fake_router
    with pytest.raises(Exception):
        asyncio.run(
            router.place_order(
                ticker="TSLA",
                qty=2.0,
                side="buy",
                brokers=["FakeA"],
                price=5.0,
                dry_run=False,
                proposal_id=None,
            )
        )


def test_router_place_order_dry_run_auto_proposes(fake_router):
    router, trade_log = fake_router
    out = asyncio.run(
        router.place_order(
            ticker="TSLA",
            qty=2.0,
            side="buy",
            brokers=["FakeA"],
            price=5.0,
            dry_run=True,
        )
    ).as_dict()
    assert out["success_count"] == 1
    assert trade_log == []  # dry-run never reaches SDK


def test_router_unknown_proposal_id_rejected(fake_router):
    router, trade_log = fake_router
    result = asyncio.run(
        router.execute_order(
            proposal_id="not-a-real-proposal-id",
            dry_run=False,
        )
    ).as_dict()
    assert result["rejected"] is True
    assert result["reason"] == "proposal_not_found"
    assert trade_log == []


def test_router_per_leg_tokens_are_single_use(fake_router):
    """Per-leg single-use: second execute_order hits token_already_used per leg."""
    router, _ = fake_router
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=2.0,
            side="buy",
            brokers=["FakeA"],
            price=5.0,
            dry_run=False,
        )
    )
    first = asyncio.run(
        router.execute_order(
            proposal_id=proposal["proposal_id"],
            dry_run=False,
        )
    ).as_dict()
    assert first["success_count"] == 1
    second = asyncio.run(
        router.execute_order(
            proposal_id=proposal["proposal_id"],
            dry_run=False,
        )
    ).as_dict()
    # Per-leg single-use → second call sees all legs already consumed
    assert second["success_count"] == 0
    assert second["failure_count"] == 1
    assert second["results"][0]["reason"] == "token_already_used"


def test_router_partial_failure_isolates_legs(fake_router, core: EnforcementCore):
    """One broker's SDK exploding does not halt sibling legs."""
    router, trade_log = fake_router

    # Replace FakeB's trade fn with one that raises
    async def boom(side, qty, ticker, price):
        trade_log.append(("FakeB-boom",))
        raise RuntimeError("FakeB SDK explosion")

    router.broker_servers["FakeB"].broker = fake_broker(
        "FakeB",
        trade_fn=boom,
        holdings_fn=router.broker_servers["FakeB"].broker.holdings_fn,
        list_accounts_fn=router.broker_servers["FakeB"].broker.list_accounts_fn,
    )

    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["FakeA", "FakeB"],
            price=5.0,
            dry_run=False,
        )
    )
    result = asyncio.run(
        router.execute_order(
            proposal_id=proposal["proposal_id"],
            dry_run=False,
        )
    ).as_dict()
    assert result["success_count"] == 1
    assert result["failure_count"] == 1
    by_broker = {r["broker"]: r for r in result["results"]}
    assert by_broker["FakeA"]["ok"]
    assert not by_broker["FakeB"]["ok"]
    assert by_broker["FakeB"]["reason"] == "broker_sdk_failure"


def test_router_fastmcp_registers_expected_tools(fake_router):
    router, _ = fake_router
    app = build_router_fastmcp_server(router)
    tools = asyncio.run(app.list_tools())
    names = {t.name for t in tools}
    assert names == EXPECTED_ROUTER_TOOLS


def test_router_loads_all_real_brokers(core: EnforcementCore):
    router = ExecutionEngine.from_all_brokers(core=core)
    out = asyncio.run(router.list_brokers())
    # Derived from the registry, not hardcoded: a literal count here goes stale
    # every time a broker is added (it said 13 when Fidelity made 14) and the
    # failure points at this assertion rather than at anything real.
    assert out["count"] == len(enabled_names())
    names = {b["broker"] for b in out["brokers"]}
    assert names == set(enabled_names())


def _account_scoped_spec(
    name: str,
    accounts: list[str],
    log: list[Any],
    *,
    account_scoped: bool = True,
) -> ResolvedBroker:
    """Simulates an account-scoped multi-account broker (default, like Fennel
    post-ADR-0006-completion): `account_scoped=True` lets its
    real-account-id legs place, and `fake_trade` accepts the `account_id`
    keyword `place_at_broker` passes in that case. Pass
    `account_scoped=False` to simulate an account-blind trade fn and
    exercise the dispatch guard (final-review C1)."""
    async def fake_trade(side, qty, ticker, price, account_id=None):
        log.append((name, side, qty, ticker, price, account_id))
        return True

    async def fake_holdings(ticker=None):
        return {ticker or "ALL": 0.0}

    async def fake_list():
        return accounts

    return fake_broker(
        name,
        trade_fn=fake_trade,
        holdings_fn=fake_holdings,
        list_accounts_fn=fake_list,
        account_scoped=account_scoped,
    )


def test_router_fans_out_per_account_for_account_scoped_broker(core: EnforcementCore):
    """A broker reporting 2 accounts produces 2 legs per fan-out call."""
    log: list[Any] = []
    spec_multi = _account_scoped_spec("RobinhoodFake", ["taxable", "ira"], log)
    spec_single = _fake_broker("FennelFake", log)
    servers = {
        s.name: InProcessBroker(s, core=core)
        for s in (spec_multi, spec_single)
    }
    router = ExecutionEngine(
        broker_servers=servers,
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["RobinhoodFake", "FennelFake"],
            price=5.0,
            dry_run=False,
        )
    )
    # 2 RobinhoodFake accounts + 1 FennelFake account = 3 legs
    assert proposal["leg_count"] == 3
    assert proposal["accounts_by_broker"]["RobinhoodFake"] == ["taxable", "ira"]
    assert proposal["accounts_by_broker"]["FennelFake"] == ["primary"]
    # Estimated USD = qty * price * leg_count = 1 * 5 * 3 = 15
    assert proposal["estimated_usd"] == 15.0

    result = asyncio.run(
        router.execute_order(
            proposal_id=proposal["proposal_id"],
            dry_run=False,
        )
    ).as_dict()
    assert result["success_count"] == 3
    assert result["failure_count"] == 0
    accounts_hit = {r["account_id"] for r in result["results"]}
    assert accounts_hit == {"taxable", "ira", "primary"}


def test_fennel_like_account_scoped_broker_enforcement_accounting_matches_live_orders(
    core: EnforcementCore,
):
    """The P1 pin: enforcement accounting must reflect every live order.

    Before the fix, Fennel minted ONE gated "primary" leg while its trade fn
    fanned out internally over every session account — with 2 accounts,
    `propose_order`'s estimate/leg-count said 1 while `execute_order`
    actually placed 2 (N) live orders: every safety number (estimate,
    per-order/daily limits, audit) was understated by N.

    This test simulates the fixed shape (a 2-account, account-scoped spec —
    exactly what Fennel's registry entry now is): `propose_order` must mint
    2 legs with the estimate reflecting BOTH, and `execute_order` must place
    exactly 2 orders — one per leg, each trade-fn call receiving its OWN
    account_id — with no internal fan-out multiplication (2 calls, never 4)."""
    log: list[Any] = []
    spec = _account_scoped_spec("FennelLike", ["acct-1", "acct-2"], log)
    router = ExecutionEngine(
        broker_servers={spec.name: InProcessBroker(spec, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=3.0,
            side="buy",
            brokers=["FennelLike"],
            price=5.0,
            dry_run=False,
        )
    )
    # Enforcement accounting reflects BOTH accounts, not one "primary" leg.
    assert proposal["leg_count"] == 2
    assert proposal["accounts_by_broker"]["FennelLike"] == ["acct-1", "acct-2"]
    # Estimate = qty * price * leg_count = 3 * 5 * 2 = 30, not 15.
    assert proposal["estimated_usd"] == 30.0

    result = asyncio.run(
        router.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    assert result["success_count"] == 2
    assert result["failure_count"] == 0

    # Exactly 2 live SDK calls — no internal fan-out multiplication (never 4).
    assert len(log) == 2
    # Each trade-fn invocation received its OWN account_id (recording fake
    # appends (name, side, qty, ticker, price, account_id) — see
    # `_account_scoped_spec`).
    accounts_dispatched = {entry[-1] for entry in log}
    assert accounts_dispatched == {"acct-1", "acct-2"}
    # And the account_ids match the per-leg PlaceResult accounting.
    accounts_hit = {r["account_id"] for r in result["results"]}
    assert accounts_hit == {"acct-1", "acct-2"}


def test_account_scoped_fan_out_with_blind_trade_fn_fails_per_leg(
    core: EnforcementCore,
):
    """Final-review C1 guard, engine-level: a multi-account discovery paired
    with an account-BLIND trade fn (today's only kind) must fail each real-
    account leg loudly — never place N blind orders."""
    log: list[Any] = []
    spec = _account_scoped_spec(
        "BlindMulti", ["taxable", "ira"], log, account_scoped=False
    )
    router = ExecutionEngine(
        broker_servers={spec.name: InProcessBroker(spec, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["BlindMulti"],
            price=5.0,
            dry_run=False,
        )
    )
    assert proposal["leg_count"] == 2
    result = asyncio.run(
        router.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    assert result["success_count"] == 0
    assert result["failure_count"] == 2
    assert all(
        r["reason"] == "account_scoped_dispatch_unsupported"
        for r in result["results"]
    )
    assert log == []  # zero live orders placed


def test_discover_accounts_dedupes_order_preserving(core: EnforcementCore):
    """Final-review I3: duplicate account ids in a broker's session account
    list must yield ONE leg each (two legs = two orders on one account)."""
    log: list[Any] = []
    spec = _account_scoped_spec(
        "DupeBroker", ["a1", "a1", "a2", "a1", "a2"], log
    )
    router = ExecutionEngine(
        broker_servers={spec.name: InProcessBroker(spec, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["DupeBroker"],
            price=5.0,
            dry_run=False,
        )
    )
    assert proposal["leg_count"] == 2
    assert proposal["accounts_by_broker"] == {"DupeBroker": ["a1", "a2"]}


def test_execute_order_missing_broker_server_is_per_leg_failure(
    fake_router, core: EnforcementCore
):
    """Final-review M1: a proposal leg whose broker server is gone at execute
    time must come back as a per-leg `broker_unavailable` failure, not a raw
    KeyError aborting the whole fan-out."""
    router, trade_log = fake_router
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["FakeA", "FakeB"],
            price=5.0,
            dry_run=False,
        )
    )
    del router.broker_servers["FakeB"]
    result = asyncio.run(
        router.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    assert result["success_count"] == 1
    assert result["failure_count"] == 1
    by_broker = {r["broker"]: r for r in result["results"]}
    assert by_broker["FakeA"]["ok"]
    missing = by_broker["FakeB"]
    assert missing["ok"] is False
    assert missing["reason"] == "broker_unavailable"
    assert missing["account_id"] == "primary"
    assert missing["detail"]
    # Only FakeA's SDK was touched.
    assert all(entry[0] == "FakeA" for entry in trade_log)


def test_execute_order_exception_leg_keeps_full_leg_shape(
    fake_router, core: EnforcementCore
):
    """Final-review M1: a leg whose dispatch RAISES (rather than returning a
    PlaceResult) must still render as a full leg dict — account_id, reason,
    detail — so renderers and completion tracking treat it like any other
    failed leg."""
    router, _ = fake_router
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["FakeA"],
            price=5.0,
            dry_run=False,
        )
    )

    async def explode(**kwargs):
        raise RuntimeError("transport blew up")

    router.broker_servers["FakeA"].place_at_broker = explode
    result = asyncio.run(
        router.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    assert result["failure_count"] == 1
    leg = result["results"][0]
    assert leg["ok"] is False
    assert leg["broker"] == "FakeA"
    assert leg["account_id"] == "primary"
    assert leg["reason"] == "exception"
    assert "transport blew up" in leg["detail"]
