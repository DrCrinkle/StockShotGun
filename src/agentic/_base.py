"""Per-broker MCP transport: FastMCP wrapping of one `InProcessBroker` + stdio entrypoint."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import interaction
from execution.in_process import InProcessBroker, ResolvedBroker


def build_fastmcp_server(
    broker: ResolvedBroker,
    core: Any | None = None,
) -> Any:
    """Wrap a ResolvedBroker into a FastMCP server with the four canonical tools.

    The MCP SDK is imported lazily so the agentic package remains importable
    on machines without the `mcp` dep installed (e.g., for offline unit tests
    of brokers).
    """
    from mcp.server.fastmcp import FastMCP  # type: ignore[attr-defined]

    server = InProcessBroker(broker, core=core)
    app = FastMCP(name=f"ssg-{broker.name.lower()}")

    @app.tool()
    async def place_at_broker(
        ticker: str,
        qty: float,
        side: str,
        account_id: str,
        dry_run: bool,
        confirmation_token: str,
        price: float | None = None,
    ) -> dict[str, Any]:
        """Place one leg of an order at this broker.

        Documented as router-internal — only the StockShotGun router MCP and
        the enforcement library are expected callers. Re-validates the gate
        regardless of caller (defense in depth).
        """
        result = await server.place_at_broker(
            ticker=ticker,
            qty=qty,
            side=side,
            price=price,
            account_id=account_id,
            dry_run=dry_run,
            confirmation_token=confirmation_token,
        )
        return result.as_dict()

    @app.tool()
    async def get_holdings_at_broker(ticker: str | None = None) -> dict[str, Any]:
        """Return this broker's holdings (optionally filtered to one ticker)."""
        raw = await server.get_holdings_at_broker(ticker)
        return {"broker": broker.name, "ticker": ticker, "holdings": raw}

    @app.tool()
    async def list_accounts_at_broker() -> dict[str, Any]:
        """Return the account_ids the router should fan out across for this broker."""
        return {"broker": broker.name, "account_ids": await server.list_accounts_at_broker()}

    @app.tool()
    async def health_check() -> dict[str, Any]:
        """Per-broker MCP liveness + breaker + capability flags."""
        return await server.health_check()

    return app


def smoke_only() -> bool:
    """`SSG_AGENTIC_SMOKE_ONLY=1`: an MCP entrypoint prints its health and
    exits instead of serving stdio, a module-loads-cleanly probe for CI that
    does not hang on stdin."""
    return os.getenv("SSG_AGENTIC_SMOKE_ONLY") == "1"


def run_stdio(broker: ResolvedBroker) -> None:
    """`python -m agentic.broker <Name>`: serve one broker over stdio, or
    print its health under `smoke_only()`."""
    if smoke_only():
        asyncio.run(_smoke_health(broker))
        return
    interaction.set_unattended(True)
    app = build_fastmcp_server(broker)
    app.run()  # stdio transport by default


async def _smoke_health(broker: ResolvedBroker) -> None:
    import json

    health = await InProcessBroker(broker).health_check()
    print(json.dumps(health, indent=2))
