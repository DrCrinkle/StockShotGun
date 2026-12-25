"""F6 — credential-boundary + raw-SQL anti-criterion enforcement (ISC-16, ISC-19).

Two layers of defense:

  1. **Static scan** of `src/agentic/` source: forbidden patterns include
     SDK credential field names (`password`, `_secret`, `oauth_token`,
     `refresh_token`, `cookies`, `session_cookie`) anywhere in tool source.
  2. **Runtime fuzz** of every router + per-broker MCP tool with fake SPECs
     that return responses containing credential-shaped string keys. The
     assertions confirm the agentic layer never PROPAGATES the credential
     keys into MCP-tool responses (the broker layer might internally hold
     them, but they MUST NOT escape).

The raw-SQL check (ISC-19) is a static scan of `agentic/` source for
`execute` with a string literal, `executescript`, `executemany` and
`sqlite3` calls; persistence belongs to `enforcement` and `rsa_domain`.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from execution.in_process import ResolvedBroker, InProcessBroker
from agentic._base import build_fastmcp_server
from execution.engine import ExecutionEngine
from agentic.router._server import build_router_fastmcp_server
from enforcement import (
    EnforcementCore,
)
from harness import engine_on, fake_broker

ROOT = Path(__file__).resolve().parents[2]
AGENTIC_DIR = ROOT / "src" / "agentic"

# Field names whose presence in a tool response would constitute a credential
# leak. Stems are matched case-insensitively.
FORBIDDEN_CREDENTIAL_STEMS = (
    "password",
    "_secret",
    "oauth_token",
    "refresh_token",
    "access_token",
    "session_cookie",
    "session_id",
    "api_key",
    "bearer_token",
    "mfa_code",
    "otp_code",
)


def _python_sources() -> list[Path]:
    return [p for p in AGENTIC_DIR.rglob("*.py") if p.is_file()]


_STRING_LITERAL_RE = re.compile(
    r"(\"\"\"[\s\S]*?\"\"\"|'''[\s\S]*?'''|\"[^\"\n]*\"|'[^'\n]*')"
)


def _strip_string_literals(text: str) -> str:
    """Replace string literals with whitespace of equal length so line numbers
    and column offsets stay stable. Notes/docstrings are humans-talking-about-
    credentials, not credentials-in-code, and shouldn't trigger the scan.
    """
    return _STRING_LITERAL_RE.sub(lambda m: " " * len(m.group(0)), text)


def test_static_no_credential_field_names_in_agentic_source():
    """ISC-16 static layer: forbidden credential stems do not appear in
    agentic source identifiers (variable names, attribute access, kwargs).
    String literals and docstrings are stripped before scanning — those are
    documentation, not credential-bearing code.
    """
    hits: list[tuple[Path, str, str]] = []
    for src_path in _python_sources():
        raw = src_path.read_text(encoding="utf-8")
        text = _strip_string_literals(raw)
        for stem in FORBIDDEN_CREDENTIAL_STEMS:
            for m in re.finditer(rf"\b\w*{re.escape(stem)}\w*\b", text, re.IGNORECASE):
                hit = m.group(0)
                line = text[: m.start()].count("\n") + 1
                hits.append((src_path.relative_to(ROOT), f"line {line}", hit))
    assert hits == [], f"credential field names leaked into agentic source: {hits}"


def test_static_no_raw_sql_in_agentic_source():
    """ISC-19 static layer: agentic/ does not run raw SQL. Persistence belongs
    to enforcement and rsa_domain.
    """
    forbidden_patterns = [
        r"\.execute\s*\(\s*['\"]",  # .execute('SELECT ...) or .execute("CREATE ...
        r"\.executescript\s*\(",
        r"\.executemany\s*\(",
        r"\bsqlite3\.\w+\s*\(",
    ]
    hits: list[tuple[Path, str, str]] = []
    for src_path in _python_sources():
        text = src_path.read_text(encoding="utf-8")
        # Strip docstrings + line comments before pattern matching
        stripped = re.sub(r'"""[\s\S]*?"""', "", text)
        stripped = re.sub(r"'''[\s\S]*?'''", "", stripped)
        stripped = "\n".join(
            ln for ln in stripped.splitlines() if not ln.lstrip().startswith("#")
        )
        for pat in forbidden_patterns:
            for m in re.finditer(pat, stripped):
                hits.append((src_path.relative_to(ROOT), pat, m.group(0)[:60]))
    assert hits == [], f"agentic/ must not run raw SQL; go through enforcement or rsa_domain: {hits}"


def _credential_leaking_spec(name: str) -> ResolvedBroker:
    """A SPEC whose async functions return credential-shaped payloads. The
    tests confirm the agentic layer never PROPAGATES these into MCP-tool
    responses — the response shapes must come from the agentic boundary, not
    from raw broker SDK returns.
    """

    async def fake_trade(side: str, qty: float, ticker: str, price: float | None) -> Any:
        return {
            "ok": True,
            # Simulated credential-shaped fields a misbehaving SDK might return:
            "session_cookie": "FAKE_COOKIE_VALUE_XYZ",
            "oauth_token": "FAKE_OAUTH_VALUE",
            "password": "should-never-leak",
        }

    async def fake_holdings(ticker: str | None = None) -> Any:
        # Holdings payloads sometimes echo session metadata — confirm none leaks
        return {
            "TSLA": 10.0,
            "session_cookie": "FAKE_SESSION",
            "refresh_token": "FAKE_REFRESH",
        }

    return fake_broker(name, trade_fn=fake_trade, holdings_fn=fake_holdings)


def _assert_no_credentials(payload: Any) -> None:
    blob = json.dumps(payload, default=str).lower()
    leaked = [stem for stem in FORBIDDEN_CREDENTIAL_STEMS if stem in blob]
    assert not leaked, f"credential stems leaked: {leaked} in payload {blob[:200]}"


@pytest.fixture
def leaky_router(core: EnforcementCore) -> ExecutionEngine:
    return engine_on(core, _credential_leaking_spec("Leaky"))


def test_runtime_broker_health_check_does_not_leak(core: EnforcementCore):
    server = InProcessBroker(_credential_leaking_spec("Leaky"), core=core)
    health = asyncio.run(server.health_check())
    _assert_no_credentials(health)


def test_runtime_broker_holdings_does_not_leak_into_router(leaky_router: ExecutionEngine):
    """Credential-shaped fields in a broker's holdings payload are stripped
    before `get_holdings` returns."""
    out = asyncio.run(leaky_router.get_holdings(ticker="TSLA"))
    _assert_no_credentials(out)


def test_runtime_router_propose_response_has_no_credentials(leaky_router: ExecutionEngine):
    out = asyncio.run(
        leaky_router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["Leaky"],
            price=5.0,
            dry_run=True,
        )
    )
    _assert_no_credentials(out)


def test_runtime_router_execute_response_has_no_credentials(leaky_router: ExecutionEngine):
    proposal = asyncio.run(
        leaky_router.propose_order(
            ticker="TSLA",
            qty=1.0,
            side="buy",
            brokers=["Leaky"],
            price=5.0,
            dry_run=False,
        )
    )
    out = asyncio.run(
        leaky_router.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    _assert_no_credentials(out)


def test_runtime_fastmcp_tools_registered_have_no_credentials_in_descriptions(
    core: EnforcementCore, leaky_router: ExecutionEngine
):
    """The FastMCP tool registry exposes tool name + inputSchema to MCP
    clients. Confirm none of those carry credential stems either."""
    router_app = build_router_fastmcp_server(leaky_router)
    broker_app = build_fastmcp_server(
        _credential_leaking_spec("Leaky"), core=core
    )
    for app in (router_app, broker_app):
        tools = asyncio.run(app.list_tools())
        for t in tools:
            blob = (t.name + " " + (t.description or "") + " " + str(t.inputSchema)).lower()
            for stem in FORBIDDEN_CREDENTIAL_STEMS:
                assert stem not in blob, (
                    f"credential stem '{stem}' leaked into tool registration: {t.name}"
                )
