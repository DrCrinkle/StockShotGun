"""Subprocess broker MCP smoke test.

Spawns one real broker MCP child (fennel — simplest, no credentials needed
for module-load and health_check) and verifies the proxy can drive it end-to-
end over MCP stdio: `health_check` + `list_accounts_at_broker` round-trip
through the subprocess and return the expected shapes.

Live order placement against a subprocess is NOT exercised here — it would
require the broker SDK's credentials in CI; the in-process tests already cover
the per-leg-token validation path that subprocess uses identically.
"""

from __future__ import annotations

import asyncio
import os

from agentic._subprocess import SubprocessBrokerProxy


def test_mcp_network_is_disabled_before_connect():
    import socket
    import pytest
    # Use only loopback and no listener. The guard must reject before any I/O.
    with socket.socket() as sock, pytest.raises(RuntimeError, match='offline MCP'):
        sock.connect(('127.0.0.1', 0))


def test_router_stdio_lists_every_enabled_broker(tmp_path):
    import sys
    from brokers.registry import enabled_names
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def check():
        params = StdioServerParameters(command=sys.executable, args=['-m', 'agentic.router'], env={
            'PYTHONPATH': 'src', 'PYTHON_DOTENV_DISABLED': '1', 'HOME': str(tmp_path),
            'SSG_STATE_DIR': str(tmp_path), 'SSG_MCP_LOG_DIR': str(tmp_path),
            'SSG_DB_PATH': str(tmp_path / 'state.db'),
        })
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                reply = await client.call_tool('list_brokers', {})
                assert not reply.isError and reply.structuredContent
                assert [e['broker'] for e in reply.structuredContent['brokers']] == enabled_names()

    asyncio.run(asyncio.wait_for(check(), 30))


def test_subprocess_proxy_health_check():
    """`SubprocessBrokerProxy` spawns the broker MCP and returns its health dict."""

    async def _check():
        proxy = SubprocessBrokerProxy(
            name="Fennel",
            extra_env={"PYTHONPATH": "src", **os.environ},
        )
        async with proxy:
            health = await proxy.health_check()
            assert health["broker"] == "Fennel"
            assert health["ok"] is True
            accounts = await proxy.list_accounts_at_broker()
            assert accounts == ["primary"]

    asyncio.run(_check())
