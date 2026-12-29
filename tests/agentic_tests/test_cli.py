"""Gated CLI tests — verify every order path routes through enforcement.

Tests use an injected ExecutionEngine built on fake broker SPECs so we exercise the
full CLI → ExecutionEngine → InProcessBroker → enforcement chain without spawning
real broker SDKs. A static-check test scans the CLI module for any direct
broker-SDK invocation (which would bypass the gate); if any appears, it fails.
"""

from __future__ import annotations

import io
import json
import re
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from execution.in_process import ResolvedBroker, InProcessBroker
from agentic.cli import run as cli_run
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from cli_runtime import ExitCode
from harness import fake_broker, make_core
from rsa_domain.service import RsaService


def _fake_spec(name: str, trade_log: list[Any], placed: bool = True) -> ResolvedBroker:
    async def fake_trade(side, qty, ticker, price):
        trade_log.append((name, side, qty, ticker, price))
        return placed

    async def fake_holdings(ticker=None):
        return {ticker or "ALL": 0.0}

    return fake_broker(name, trade_fn=fake_trade, holdings_fn=fake_holdings)


@pytest.fixture
def router(tmp_path: Path) -> tuple[ExecutionEngine, list[Any]]:
    log: list[Any] = []
    core = make_core(tmp_path)
    specs = [_fake_spec("FakeA", log), _fake_spec("FakeB", log)]
    servers = {s.name: InProcessBroker(s, core=core) for s in specs}
    return ExecutionEngine(
        broker_servers=servers,
        core=core,
        provider=PermissiveAccountStatusProvider(),
    ), log


def _capture(argv: list[str], r: ExecutionEngine) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_run(argv, engine=r)
    return rc, buf.getvalue()


def test_operator_halt_reset_requires_interactive_review(router, monkeypatch):
    import sys
    from enforcement.audit_log import AuditEntry
    engine, log = router
    engine.core.audit.append(AuditEntry(ts='', kind='fill', dry_run=False, extra={'halt': 'session_drawdown'}))
    argv = ['reset-halt', '--reason', 'verified statement']
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    assert _capture(argv, engine)[0] != 0
    assert engine.core.audit.risk_state()[0] == 'session_drawdown'
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr('builtins.input', lambda prompt: 'RESET')
    assert _capture(argv, engine)[0] == 0
    assert engine.core.audit.risk_state()[0] is None
    assert not log


def test_cli_list_brokers_returns_both(router):
    r, _ = router
    rc, out = _capture(["--json", "list-brokers"], r)
    assert rc == 0
    payload = json.loads(out)
    assert payload["count"] == 2


def test_cli_dry_run_does_not_hit_broker_sdks(router):
    r, log = router
    rc, out = _capture(
        ["--json", "dry-run", "buy", "10", "TSLA", "--price", "5.0"], r
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["proposal"]["proposal_id"]
    assert payload["execution"]["success_count"] == 2
    assert log == []  # no broker SDK invoked


def test_cli_propose_then_execute_live_routes_through_gate(router):
    r, log = router
    rc1, out1 = _capture(
        [
            "--json", "propose", "buy", "2", "TSLA",
            "--brokers", "FakeA,FakeB", "--price", "5.0", "--live",
        ],
        r,
    )
    assert rc1 == 0
    proposal = json.loads(out1)
    pid = proposal["proposal_id"]

    rc2, out2 = _capture(["--json", "execute", pid, "--live"], r)
    assert rc2 == 0
    result = json.loads(out2)
    assert result["success_count"] == 2
    assert {entry[0] for entry in log} == {"FakeA", "FakeB"}


@pytest.mark.parametrize("command", ["propose", "dry-run"])
@pytest.mark.parametrize("named", ["", " , "])
def test_cli_empty_broker_list_is_refused_not_widened_to_every_broker(router, command, named):
    r, log = router
    rc, out = _capture(
        ["--json", command, "buy", "1", "TSLA", "--brokers", named, "--price", "5.0"], r
    )
    assert rc == ExitCode.INVALID_ARGS
    assert "--brokers" in json.loads(out)["error"]
    assert log == []


def test_cli_execute_unknown_proposal_id_fails(router):
    r, _ = router
    rc, out = _capture(["--json", "execute", "not-a-real-id", "--live"], r)
    payload = json.loads(out)
    assert payload["rejected"] is True
    assert payload["reason"] == "proposal_not_found"
    assert rc == ExitCode.FULL_BROKER_FAILURE  # a rejection fails the command, like the operator CLI


def test_cli_audit_verify_clean_log_returns_ok(router):
    r, _ = router
    # Generate some audit entries
    _capture(["--json", "dry-run", "buy", "1", "TSLA", "--price", "5.0"], r)
    rc, out = _capture(["--json", "audit-verify"], r)
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["first_break"] is None


def test_cli_audit_verify_detects_tamper(router):
    r, _ = router
    _capture(["--json", "dry-run", "buy", "1", "TSLA", "--price", "5.0"], r)
    raw = r.core.audit.path.read_text(encoding="utf-8")
    r.core.audit.path.write_text(
        raw.replace('"kind":"propose"', '"kind":"PROPOSE"', 1), encoding="utf-8"
    )
    rc, out = _capture(["--json", "audit-verify"], r)
    payload = json.loads(out)
    assert payload["ok"] is False
    assert rc == 1


def test_cli_holdings_fans_out(router):
    r, _ = router
    rc, out = _capture(["--json", "holdings", "TSLA"], r)
    assert rc == 0
    payload = json.loads(out)
    assert payload["ticker"] == "TSLA"
    assert len(payload["brokers"]) == 2


def _propose_live(r: ExecutionEngine, *extra: str) -> str:
    rc, out = _capture(
        ["--json", "propose", "buy", "2", "TSLA", "--price", "5.0", "--live", *extra], r
    )
    assert rc == 0, out
    return json.loads(out)["proposal_id"]


def test_a_live_buy_executed_here_is_written_to_the_rsa_ledger(router, tmp_path: Path):
    r, _ = router
    pid = _propose_live(r)
    rc, out = _capture(["--json", "execute", pid, "--live", "--split-ratio", "1:10"], r)

    assert rc == ExitCode.SUCCESS
    (trade,) = RsaService(str(tmp_path / "automation.sqlite3")).status().trades
    assert (trade.ticker, trade.split_ratio) == ("TSLA", "1:10")
    assert sorted(p.broker for p in trade.positions) == ["FakeA", "FakeB"]
    assert any("RSA ledger: trade #" in m for m in json.loads(out)["messages"])


def test_a_live_buy_with_no_split_ratio_is_reported_not_recorded(router, tmp_path: Path):
    r, _ = router
    rc, out = _capture(["--json", "execute", _propose_live(r), "--live"], r)

    assert rc == ExitCode.SUCCESS
    assert RsaService(str(tmp_path / "automation.sqlite3")).status().trades == []
    assert any("NOT recorded in the RSA ledger" in m for m in json.loads(out)["messages"])


def test_a_partly_failed_execution_exits_partial_failure(tmp_path: Path):
    log: list[Any] = []
    core = make_core(tmp_path)
    specs = [_fake_spec("FakeA", log), _fake_spec("FakeB", log, placed=False)]
    r = ExecutionEngine(
        broker_servers={s.name: InProcessBroker(s, core=core) for s in specs},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    rc, out = _capture(["--json", "execute", _propose_live(r), "--live"], r)

    assert rc == ExitCode.PARTIAL_BROKER_FAILURE  # was 0: any one leg placing read as success
    assert json.loads(out)["success_count"] == 1


def test_propose_runs_each_brokers_preflight_check(router):
    r, _ = router

    async def refuse(*a):
        return (False, "Insufficient shares (0 available)")

    r.validators = {"FakeB": refuse}
    rc, out = _capture(["--json", "propose", "buy", "1", "TSLA", "--price", "5.0"], r)

    payload = json.loads(out)
    assert rc == ExitCode.SUCCESS
    assert payload["brokers"] == ["FakeA"]
    assert payload["validation_skipped"] == [
        {"broker": "FakeB", "reason": "Insufficient shares (0 available)"}
    ]


def _refuse_everywhere(r: ExecutionEngine) -> None:
    async def refuse(*a):
        return (False, "no buying power")

    r.validators = {"FakeA": refuse, "FakeB": refuse}


def test_propose_with_every_broker_failing_preflight_proposes_nothing(router):
    r, _ = router
    _refuse_everywhere(r)
    rc, out = _capture(["--json", "propose", "buy", "1", "TSLA", "--price", "5.0"], r)

    payload = json.loads(out)
    assert rc == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert payload["reason"] == "preflight_failed"
    assert [s["broker"] for s in payload["validation_skipped"]] == ["FakeA", "FakeB"]


def test_dry_run_with_every_broker_failing_preflight_executes_nothing(router):
    r, log = router
    _refuse_everywhere(r)
    rc, out = _capture(["--json", "dry-run", "buy", "1", "TSLA", "--price", "5.0"], r)

    payload = json.loads(out)
    assert rc == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert payload["proposal"] is None and payload["execution"] is None
    assert log == []


@pytest.mark.parametrize("command", ["propose", "dry-run"])
def test_an_order_every_broker_sat_out_at_discovery_is_reported_alike(tmp_path: Path, command):
    """`propose` and `dry-run` both report `reason` and `discovery_skipped`."""
    async def trade(side, qty, ticker, price):
        raise AssertionError("nothing may be placed")

    async def holdings(ticker=None):
        return {}

    async def accounts():
        raise RuntimeError("token refresh in flight")

    core = make_core(tmp_path)
    broker = fake_broker("Public", trade_fn=trade, holdings_fn=holdings, list_accounts_fn=accounts)
    engine = ExecutionEngine(
        broker_servers={"Public": InProcessBroker(broker, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    rc, out = _capture(["--json", command, "buy", "1", "TSLA", "--price", "5.0"], engine)

    payload = json.loads(out)
    assert rc == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert payload["ok"] is False
    assert payload["reason"] == "account_discovery_failed"
    assert payload["discovery_skipped"] == [
        {"broker": "Public", "reason": "RuntimeError: token refresh in flight"}
    ]
    assert payload["validation_skipped"] == []


def test_a_live_sell_is_never_written_to_the_ledger(router, tmp_path: Path):
    r, _ = router
    rc, out = _capture(
        ["--json", "propose", "sell", "1", "TSLA", "--price", "5.0", "--live"], r
    )
    pid = json.loads(out)["proposal_id"]
    rc, out = _capture(["--json", "execute", pid, "--live", "--split-ratio", "1:10"], r)

    assert rc == ExitCode.SUCCESS
    assert RsaService(str(tmp_path / "automation.sqlite3")).status().trades == []
    assert not any("RSA ledger" in m for m in json.loads(out)["messages"])


def test_a_dry_run_execute_is_never_written_to_the_ledger(router, tmp_path: Path):
    r, _ = router
    rc, out = _capture(["--json", "propose", "buy", "1", "TSLA", "--price", "5.0"], r)
    pid = json.loads(out)["proposal_id"]
    rc, _ = _capture(["--json", "execute", pid, "--split-ratio", "1:10"], r)

    assert rc == ExitCode.SUCCESS
    assert RsaService(str(tmp_path / "automation.sqlite3")).status().trades == []


def test_a_gate_refusal_is_a_refusal(router):
    r, _ = router
    rc, out = _capture(
        ["--json", "propose", "buy", "1", "TSLA", "--brokers", "Nope", "--price", "5.0"], r
    )
    payload = json.loads(out)
    assert rc == ExitCode.INVALID_ARGS
    assert payload["ok"] is False and payload["reason"] != "internal_error"


def test_an_unexpected_exception_is_an_error_not_a_refusal(router, monkeypatch):
    r, _ = router

    async def explode(**kwargs):
        raise RuntimeError("engine bug")

    monkeypatch.setattr(r, "propose_order", explode)
    rc, out = _capture(["--json", "propose", "buy", "1", "TSLA", "--price", "5.0"], r)

    assert rc == ExitCode.INTERNAL_ERROR
    assert json.loads(out) == {
        "ok": False, "reason": "internal_error", "error": "RuntimeError: engine bug"
    }


def test_static_no_direct_broker_sdk_calls_in_cli():
    """Static check: the gated CLI module must NOT call broker `Trade` /
    `GetHoldings` functions directly. Every order path must go through the
    ExecutionEngine (which goes through the gate). If this test fails, someone added
    a direct broker call that bypasses enforcement.
    """
    cli_path = Path(__file__).resolve().parents[2] / "src" / "agentic" / "cli.py"
    source = cli_path.read_text(encoding="utf-8")
    # Drop comment lines so example phrasing doesn't trigger
    source_lines = [
        ln for ln in source.splitlines()
        if not ln.lstrip().startswith("#")
    ]
    code = "\n".join(source_lines)
    forbidden_patterns = [
        r"\bfrom brokers import\b",
        r"\b\w+Trade\s*\(",
        r"\b\w+GetHoldings\s*\(",
    ]
    hits: list[tuple[str, str]] = []
    for pat in forbidden_patterns:
        for m in re.finditer(pat, code):
            line = code[: m.start()].count("\n") + 1
            hits.append((pat, f"line {line}: {m.group(0)}"))
    assert hits == [], f"gated CLI must not call broker SDK directly: {hits}"
