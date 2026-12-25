from __future__ import annotations

import asyncio
from typing import Any

from execution.in_process import ResolvedBroker
from agentic._base import build_fastmcp_server
from agentic._subprocess import _extract_dict
from execution.engine import PermissiveAccountStatusProvider
from enforcement import (
    BrokerAccount,
    EnforcementCore,
    OrderIntent,
    OrderSide,
)
from harness import fake_broker

EXPECTED_TOOLS = {
    "place_at_broker",
    "get_holdings_at_broker",
    "list_accounts_at_broker",
    "health_check",
}


def _fake_spec() -> ResolvedBroker:
    async def fake_trade(
        side: str, qty: float, ticker: str, price: float | None, account_id: str | None = None
    ) -> Any:
        return True

    async def fake_holdings(ticker: str | None = None) -> Any:
        return {ticker or "ALL": 0.0}

    # account_scoped: the round-trip below places a leg at the real account id
    # "acc1", so place_at_broker passes fake_trade the `account_id` keyword.
    return fake_broker(
        "FakeBroker",
        trade_fn=fake_trade,
        holdings_fn=fake_holdings,
        account_scoped=True,
    )


def test_fastmcp_server_registers_canonical_tools(core: EnforcementCore):
    app = build_fastmcp_server(_fake_spec(), core=core)
    tools = asyncio.run(app.list_tools())
    names = {t.name for t in tools}
    assert names == EXPECTED_TOOLS, f"unexpected tools: {names}"


def test_each_tool_has_a_documented_schema(core: EnforcementCore):
    app = build_fastmcp_server(_fake_spec(), core=core)
    tools = {t.name: t for t in asyncio.run(app.list_tools())}
    place = tools["place_at_broker"]
    schema = place.inputSchema
    props = schema["properties"]
    required = set(schema["required"])
    # The 6 mandatory args (price is optional with default None)
    assert {"ticker", "qty", "side", "account_id", "dry_run", "confirmation_token"} <= required
    assert "price" in props
    assert props["ticker"]["type"] == "string"


def test_place_at_broker_tool_round_trips_through_fastmcp(core: EnforcementCore):
    """Call the tool function as FastMCP would — through the dict-shaped boundary."""
    spec = _fake_spec()
    app = build_fastmcp_server(spec, core=core)
    intent = OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=10.0,
        targets=(BrokerAccount(spec.name, "acc1"),),
        price=5.0,
        dry_run=False,
    )

    proposal, _ = core.propose_order(intent, PermissiveAccountStatusProvider(), ref_price=5.0)

    result = asyncio.run(
        app.call_tool(
            "place_at_broker",
            {
                "ticker": "TSLA",
                "qty": 10.0,
                "side": "buy",
                "account_id": "acc1",
                "dry_run": False,
                "confirmation_token": proposal.legs[0].token,
                "price": 5.0,
            },
        )
    )
    payload = _extract_dict(result)
    assert payload["ok"] is True
    assert payload["broker"] == spec.name
    assert payload["dry_run"] is False
    assert payload["idempotency_key"]


def test_health_check_tool_returns_metadata(core: EnforcementCore):
    spec = _fake_spec()
    app = build_fastmcp_server(spec, core=core)
    result = asyncio.run(app.call_tool("health_check", {}))
    assert _extract_dict(result)["broker"] == spec.name
