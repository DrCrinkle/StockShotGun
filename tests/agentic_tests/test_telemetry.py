"""F10 — structured logging for MCP tool invocations (ISC-30, 31, 32).

Each test runs a router/broker method and inspects the freshly-written
`logs/mcp-{date}.jsonl` line(s) for the required fields.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

import pytest

from execution.in_process import ResolvedBroker, InProcessBroker
from execution.telemetry import configure_telemetry_log, reset_telemetry_log
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from enforcement import (
    EnforcementCore,
)
from harness import fake_broker, make_core


def _fake_spec(name: str) -> ResolvedBroker:
    async def fake_trade(side, qty, ticker, price):
        return True

    async def fake_holdings(ticker=None):
        return {ticker or "ALL": 0.0}

    return fake_broker(name, trade_fn=fake_trade, holdings_fn=fake_holdings)


@pytest.fixture
def telemetry_dir(tmp_path: Path) -> Iterator[Path]:
    reset_telemetry_log()
    d = tmp_path / "telemetry_logs"
    configure_telemetry_log(d)
    yield d
    reset_telemetry_log()


@pytest.fixture
def core(tmp_path: Path) -> EnforcementCore:
    return make_core(tmp_path)


@pytest.fixture
def router(core: EnforcementCore) -> ExecutionEngine:
    specs = [_fake_spec("FakeA"), _fake_spec("FakeB")]
    servers = {s.name: InProcessBroker(s, core=core) for s in specs}
    return ExecutionEngine(
        broker_servers=servers,
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )


def _read_log(d: Path) -> list[dict[str, Any]]:
    fname = f"mcp-{datetime.now(UTC).date().isoformat()}.jsonl"
    p = d / fname
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_health_check_emits_log_line(telemetry_dir: Path, router: ExecutionEngine):
    asyncio.run(router.broker_servers["FakeA"].health_check())
    lines = _read_log(telemetry_dir)
    assert lines, "no telemetry line written"
    rec = next(r for r in lines if r["tool"] == "health_check")
    assert rec["ok"] is True
    assert "ts" in rec and rec["ts"]
    assert "duration_ms" in rec and isinstance(rec["duration_ms"], (int, float))
    assert rec["broker"] == "FakeA"


def test_router_list_brokers_emits_line_with_required_fields(
    telemetry_dir: Path, router: ExecutionEngine
):
    asyncio.run(router.list_brokers())
    lines = _read_log(telemetry_dir)
    rec = next(r for r in lines if r["tool"] == "router.list_brokers")
    required_fields = {"ts", "tool", "args", "dry_run", "ok", "duration_ms", "result_summary"}
    assert required_fields <= set(rec.keys())
    assert rec["dry_run"] is False  # ISC-32: explicit field
    assert rec["result_summary"]["shape"] == "dict"


def test_every_registered_tool_emits_one_redacted_event(
    telemetry_dir: Path, router: ExecutionEngine, core: EnforcementCore
):
    """Invoke the public handlers, including fan-out, before counting JSONL rows."""
    from agentic._base import build_fastmcp_server
    from agentic.router._server import build_router_fastmcp_server

    order = {"ticker": "TEST", "qty": 1, "side": "buy", "price": 1.0}
    trade = {"trade_id": 999}
    router_cases = {
        "list_brokers": {},
        "get_holdings": {"ticker": "TEST"},
        "get_rsa_trade": trade,
        "run_sweep": trade,
        "recap_ingest": {"recap_text": "private-recap"},
        "scan_signals": {"refresh": False},
        # The offline EDGAR guards turn both lookups into structured failures.
        "scan_split_filings": {},
        "find_split_filings": {"ticker": "TEST"},
        "dismiss_edgar_lead": {"lead_id": 999, "reason": "private-note"},
        "dismiss_signal": {"signal_id": 999, "reason": "private-note"},
        "promote_signal": {"signal_id": 999},
        "sell_arrived": trade,
        "record_rsa_trade": {
            "ticker": "TEST", "split_ratio": "1:10",
            "execution": {"dry_run": True, "detail": "private-payload"},
        },
        "propose_order": order,
        "execute_order": {"proposal_id": "not-a-real-proposal", "dry_run": True},
        "place_order": order,
    }
    broker_cases = {
        "health_check": {},
        "list_accounts_at_broker": {},
        "get_holdings_at_broker": {"ticker": "TEST"},
        "place_at_broker": {
            **order, "account_id": "private-account", "dry_run": True,
            "confirmation_token": "not-a-real-confirmation",
        },
    }
    for app, prefix, cases in (
        (build_router_fastmcp_server(router), "router.", router_cases),
        (build_fastmcp_server(_fake_spec("FakeA"), core), "", broker_cases),
    ):
        assert {t.name for t in asyncio.run(app.list_tools())} == set(cases)
        for name, args in cases.items():
            before = len(_read_log(telemetry_dir))
            asyncio.run(app.call_tool(name, args))
            emitted = _read_log(telemetry_dir)[before:]
            assert [event["tool"] for event in emitted] == [prefix + name]
            record = emitted[0]
            assert record["ts"] and record["duration_ms"] >= 0
            assert isinstance(record["ok"], bool) and record["result_summary"]["shape"]
            assert isinstance(record["args"], dict)
            rehearsal = name in {"propose_order", "place_order", "execute_order", "run_sweep", "place_at_broker"}
            assert record["dry_run"] is rehearsal
            assert record["mode"] == ("dry_run" if rehearsal else "standard")
            assert "private-" not in json.dumps(record)
            assert "not-a-real-" not in json.dumps(record)
            if name in {"get_rsa_trade", "execute_order", "place_at_broker"}:
                assert record["ok"] is False


def test_concurrent_calls_keep_independent_events_and_default_modes(
    telemetry_dir: Path, router: ExecutionEngine
):
    from agentic.router.rsa_tools import RsaTools

    async def run():
        rsa = RsaTools(router)
        await asyncio.gather(
            router.place_order(ticker="TEST", qty=1, side="buy", price=2.0),
            router.get_holdings(),
            rsa.run_sweep(999, True),
            rsa.run_sweep(998, False),
        )

    asyncio.run(run())
    assert sorted((r["tool"], r["mode"]) for r in _read_log(telemetry_dir)) == [
        ("router.get_holdings", "standard"),
        ("router.place_order", "dry_run"),
        ("router.run_sweep", "dry_run"),
        ("router.run_sweep", "live"),
    ]


def test_holdings_failure_is_counted_without_losing_sibling_or_logging_detail(
    telemetry_dir: Path, router: ExecutionEngine, monkeypatch: pytest.MonkeyPatch
):
    async def unavailable(ticker):
        raise RuntimeError("private-detail")

    monkeypatch.setattr(router.broker_servers["FakeA"], "get_holdings_at_broker", unavailable)
    result = asyncio.run(router.get_holdings(ticker="TEST"))
    assert [row["ok"] for row in result["brokers"]] == [False, True]
    (event,) = _read_log(telemetry_dir)
    assert event["ok"] is False
    assert event["result_summary"]["failure_count"] == 1
    assert event["result_summary"]["success_count"] == 1
    assert "private-detail" not in json.dumps(event)


def test_propose_order_log_distinguishes_dry_run_from_live(
    telemetry_dir: Path, router: ExecutionEngine
):
    asyncio.run(
        router.propose_order(
            ticker="TSLA", qty=1, side="buy",
            brokers=["FakeA"], price=5.0, dry_run=True,
        )
    )
    asyncio.run(
        router.propose_order(
            ticker="TSLA", qty=1, side="buy",
            brokers=["FakeA"], price=5.0, dry_run=False,
        )
    )
    lines = _read_log(telemetry_dir)
    proposes = [r for r in lines if r["tool"] == "router.propose_order"]
    assert len(proposes) == 2
    flags = sorted(r["dry_run"] for r in proposes)
    assert flags == [False, True], "ISC-32: dry_run field must distinguish live vs dry-run"


def test_log_redacts_tokens_to_prefix(telemetry_dir: Path, router: ExecutionEngine):
    """`proposal_id` / `confirmation_token` in kwargs must be truncated."""
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA", qty=1, side="buy",
            brokers=["FakeA"], price=5.0, dry_run=False,
        )
    )
    pid = proposal["proposal_id"]
    asyncio.run(router.execute_order(proposal_id=pid, dry_run=False))
    lines = _read_log(telemetry_dir)
    exec_line = next(r for r in lines if r["tool"] == "router.execute_order")
    logged = exec_line["args"]["kwargs"]["proposal_id"]
    assert logged != pid, "proposal_id must be truncated"
    assert logged.endswith("…")
    assert len(logged) <= 9  # 8 chars + ellipsis


def test_log_omits_credential_keys_from_args(telemetry_dir: Path):
    """Credential-shaped keys in a logged tool's args (any depth) never reach
    the log line; ordinary fields do."""
    from execution.telemetry import logged_tool

    class Tool:
        @logged_tool(tool="probe")
        async def call(self, password: str, **kwargs: Any) -> dict[str, Any]:
            return {"leak-as-account-key": [], "ok": True}

    asyncio.run(
        Tool().call(
            "leak-as-positional-password",
            broker="FakeA",
            session_cookie="leak",
            nested={"password": "leak2", "qty": 10},
        )
    )
    rec = next(r for r in _read_log(telemetry_dir) if r["tool"] == "probe")
    blob = json.dumps(rec).lower()
    assert "session_cookie" not in blob
    assert "password" not in blob
    assert "leak" not in blob
    assert "qty" in blob  # legitimate field survives


def test_log_path_uses_daily_rotation_filename(telemetry_dir: Path, router: ExecutionEngine):
    asyncio.run(router.list_brokers())
    today = datetime.now(UTC).date().isoformat()
    expected = telemetry_dir / f"mcp-{today}.jsonl"
    assert expected.exists(), f"daily-rotated log file missing: {expected}"


def test_log_writes_to_the_project_logs_directory_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """ISC-31 — default destination is the project's `logs/`, wherever the
    process was started from."""
    import settings
    from execution.telemetry import telemetry_log

    monkeypatch.delenv("SSG_MCP_LOG_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    reset_telemetry_log()
    try:
        assert telemetry_log().dir == settings.PROJECT_ROOT / "logs"
    finally:
        reset_telemetry_log()


def test_failed_call_records_error_reason(telemetry_dir: Path, router: ExecutionEngine):
    """When a router call raises, the log line records ok=false + error_reason."""
    from enforcement import GateError

    with pytest.raises(GateError):
        asyncio.run(router.get_holdings(brokers=["NotABroker"]))
    (failed,) = _read_log(telemetry_dir)
    assert failed["tool"] == "router.get_holdings"
    assert failed["ok"] is False
    assert failed["error_reason"] is not None
    assert failed["result_summary"]["shape"] == "error"


def test_telemetry_failure_does_not_replace_result_or_exception(
    telemetry_dir: Path, router: ExecutionEngine, monkeypatch: pytest.MonkeyPatch
):
    from enforcement import GateError
    from execution.telemetry import telemetry_log

    def unavailable(record):
        raise OSError("unwritable")

    monkeypatch.setattr(telemetry_log(), "append", unavailable)
    assert asyncio.run(router.list_brokers())["count"] == 2
    with pytest.raises(GateError):
        asyncio.run(router.get_holdings(brokers=["NotABroker"]))
