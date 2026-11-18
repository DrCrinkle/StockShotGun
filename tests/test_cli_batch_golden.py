"""Golden tests for the `--from-file` batch path (`cli.batch.run_batch`).

Pinned: one propose and one execute per order; every order proposed before
any executes, so the first gate rejection aborts the batch before fan-out;
an execute-time rejection raises FULL_BROKER_FAILURE carrying the work
already done; dry-run is a full-pipeline rehearsal; account-discovery skips
are reported.

Driven in-process with a `Brokerage` holding the shared `FakeEngine`.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from cli.batch import run_batch
from cli.common import Brokerage
from cli_runtime import CliRuntimeError, ExitCode
from engine_fake import FakeEngine
from enforcement import GateError
from execution.ports import ExecutionResult, PlaceResult

BANNER = "DRY RUN — full pipeline rehearsal, no orders placed"


def _ctx(**over):
    base = dict(output_format="json", mock_brokers=False, dry_run=False)
    base.update(over)
    return SimpleNamespace(**base)


async def _no_sessions(brokers):
    return None


def _batch(tmp_path, orders, engine, context=None, broker=None):
    path = tmp_path / "batch.json"
    path.write_text(json.dumps({"orders": orders}), encoding="utf-8")
    args = SimpleNamespace(action="buy", from_file=str(path), broker=broker)
    return asyncio.run(
        run_batch(
            args,
            parser=None,
            context=context or _ctx(),
            brokerage=Brokerage(engine=engine, init_sessions=_no_sessions),
        )
    )


def _order(action, ticker, brokers=("Public",)):
    return {"action": action, "quantity": 1, "ticker": ticker, "brokers": list(brokers)}


def _failed(pid, ticker, side, broker="Public"):
    return ExecutionResult(
        proposal_id=pid,
        dry_run=False,
        ticker=ticker,
        side=side,
        qty=1,
        legs=(
            PlaceResult(broker=broker, account_id="primary", ok=False, dry_run=False,
                        idempotency_key=f"k-{pid}", reason="boom", detail="broker error"),
        ),
    )


def _rejection(pid):
    return ExecutionResult.rejected(
        pid, False, "proposal_not_found", f"no proposal with id {pid}"
    )


def _discovery_skip(broker, detail):
    return {
        "proposal_id": "p1",
        "estimated_usd": 1.0,
        "leg_count": 1,
        "accounts_by_broker": {"Public": ["primary"]},
        "skipped_brokers": [
            {"broker": broker, "account_id": "", "reason": "account_discovery_failed",
             "detail": detail}
        ],
    }


def test_batch_envelope_is_pinned(tmp_path):
    engine = FakeEngine()
    exit_code, data = _batch(
        tmp_path, [_order("buy", "tsla"), _order("sell", "AAPL", ["Public", "Robinhood"])], engine
    )

    assert exit_code == ExitCode.SUCCESS
    assert {k: v for k, v in data.items() if k != "messages"} == {
        "batch": True,
        "dry_run": False,
        "order_count": 2,
        "brokers": ["Public", "Robinhood"],
        "results": {
            "successful": 3,
            "failed": 0,
            "skipped": 0,
            "statuses": [
                {"ticker": "TSLA", "action": "buy", "successful": ["Public"],
                 "failed": [], "skipped": []},
                {"ticker": "AAPL", "action": "sell", "successful": ["Public", "Robinhood"],
                 "failed": [], "skipped": []},
            ],
        },
        "validation_skipped": [],
        "discovery_skipped": [],
    }


def test_batch_proposes_every_order_before_executing_any(tmp_path):
    engine = FakeEngine()
    _batch(tmp_path, [_order("buy", "TSLA"), _order("sell", "AAPL")], engine)

    assert [c for c in engine.call_order if c in {"propose_order", "execute_order"}] == [
        "propose_order", "propose_order", "execute_order", "execute_order",
    ]
    assert [c["proposal_id"] for c in engine.calls_to("execute_order")] == ["p1", "p2"]
    assert all(c["dry_run"] is False for c in engine.calls_to("execute_order"))


def test_batch_aborts_wholesale_on_first_gate_rejection(tmp_path):
    gate_err = GateError("frozen ticker")
    gate_err.reason = "frozen_ticker"
    engine = FakeEngine(proposals=[None, gate_err])

    with pytest.raises(CliRuntimeError) as excinfo:
        _batch(tmp_path, [_order("buy", "TSLA"), _order("buy", "AAPL")], engine)

    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert len(engine.calls_to("propose_order")) == 2
    assert engine.calls_to("execute_order") == []


def test_batch_execute_rejection_raises_full_broker_failure(tmp_path):
    engine = FakeEngine(executions=[_rejection("p1")])
    with pytest.raises(CliRuntimeError) as excinfo:
        _batch(tmp_path, [_order("buy", "TSLA")], engine)

    assert excinfo.value.exit_code == ExitCode.FULL_BROKER_FAILURE


def test_batch_execute_rejection_carries_completed_results_in_details(tmp_path):
    engine = FakeEngine(executions=[None, _rejection("p2")])
    with pytest.raises(CliRuntimeError) as excinfo:
        _batch(tmp_path, [_order("buy", "TSLA"), _order("sell", "AAPL")], engine)

    assert excinfo.value.exit_code == ExitCode.FULL_BROKER_FAILURE
    details = excinfo.value.details
    assert details["completed_orders"] == 1
    assert details["completed_results"]["successful"] == 1
    assert details["completed_results"]["failed"] == 0
    assert details["reason"] == "proposal_not_found"
    assert details["proposal_id"] == "p2"


def test_batch_aggregates_partial_failures_across_orders(tmp_path):
    engine = FakeEngine(executions=[None, _failed("p2", "AAPL", "sell")])
    exit_code, data = _batch(tmp_path, [_order("buy", "TSLA"), _order("sell", "AAPL")], engine)

    assert exit_code == ExitCode.PARTIAL_BROKER_FAILURE
    assert data["results"]["successful"] == 1
    assert data["results"]["failed"] == 1
    assert len(data["results"]["statuses"]) == 2
    assert any("Public" in m and "boom" in m for m in data["messages"])


def test_batch_dry_run_is_full_pipeline_rehearsal(tmp_path):
    engine = FakeEngine()
    exit_code, data = _batch(tmp_path, [_order("buy", "TSLA")], engine, _ctx(dry_run=True))

    assert engine.calls_to("propose_order")[0]["dry_run"] is True
    assert engine.calls_to("execute_order")[0]["dry_run"] is True
    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 1
    assert data["messages"].count(BANNER) == 1


def test_batch_dry_run_banner_prints_once_in_text_mode(tmp_path, capsys):
    _batch(tmp_path, [_order("buy", "TSLA")], FakeEngine(), _ctx(dry_run=True, output_format="text"))
    assert capsys.readouterr().out.count(BANNER) == 1


def test_batch_surfaces_account_discovery_skips(tmp_path):
    detail = "Fennel: spec is account_scoped but session yielded no real account_ids"
    engine = FakeEngine(proposals=[_discovery_skip("Fennel", detail), None])
    exit_code, data = _batch(tmp_path, [_order("buy", "TSLA"), _order("sell", "AAPL")], engine)

    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 2
    assert data["discovery_skipped"] == [{"broker": "Fennel", "reason": detail}]
    assert data["results"]["skipped"] == 1
    discovery_lines = [m for m in data["messages"] if "[discovery]" in m]
    assert len(discovery_lines) == 1
    assert "Fennel" in discovery_lines[0]
    assert "TSLA" in discovery_lines[0]
    assert "account_scoped" in discovery_lines[0]


def test_batch_discovery_skip_reaches_stdout_in_text_mode(tmp_path, capsys):
    engine = FakeEngine(proposals=[_discovery_skip("Fennel", "Fennel: no real account_ids")])
    _batch(tmp_path, [_order("buy", "TSLA")], engine, _ctx(output_format="text"))

    out = capsys.readouterr().out
    assert "[discovery] ⚠ Fennel skipped" in out
    assert "no real account_ids" in out


def test_batch_broker_flag_overrides_every_order(tmp_path):
    engine = FakeEngine()
    _, data = _batch(
        tmp_path, [_order("buy", "TSLA"), _order("sell", "AAPL")], engine, broker=["Robinhood"]
    )

    assert [c["brokers"] for c in engine.calls_to("propose_order")] == [["Robinhood"], ["Robinhood"]]
    assert data["brokers"] == ["Robinhood"]


def test_batch_collects_every_orders_invalid_brokers_in_one_refusal(tmp_path):
    engine = FakeEngine()
    with pytest.raises(CliRuntimeError) as refused:
        _batch(
            tmp_path,
            [
                _order("buy", "TSLA", ("Public", "DSPAC")),
                _order("buy", "AAPL"),
                _order("sell", "KAPA", ("Nope", "Public", "Fenel")),
            ],
            engine,
        )

    assert refused.value.exit_code == ExitCode.INVALID_ARGS
    assert refused.value.message == "Batch order validation failed"
    assert refused.value.details == {
        "file": str(tmp_path / "batch.json"),
        "validation_errors": [
            "order[1]: invalid brokers: DSPAC",
            "order[3]: invalid brokers: Nope, Fenel",
        ],
    }
    assert engine.calls_to("propose_order") == []


def test_batch_with_no_enabled_broker_is_a_missing_credentials_refusal(tmp_path, monkeypatch):
    from brokers import registry

    monkeypatch.setattr(registry, "BROKERS", {})
    with pytest.raises(CliRuntimeError) as refused:
        _batch(tmp_path, [_order("buy", "TSLA")], FakeEngine())

    assert refused.value.exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert refused.value.message == "No broker credentials configured"
    assert refused.value.details is None
