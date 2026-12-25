"""The one order-submission flow (`orders.submission.submit_orders`).

Every surface that places orders (buy/sell, batch, automate, TUI) runs it, so
its guarantees are pinned here once: sessions before the engine, every order
proposed before any executes, a gate refusal stops the run before fan-out,
the rejection policy each surface chooses, best-effort progress lines, and
`on_executed` firing before the next order runs.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from pathlib import Path

import pytest

from orders.submission import (
    DRY_RUN_BANNER,
    Order,
    OrderRefused,
    submit_orders,
)
from engine_fake import FakeEngine
from enforcement import GateError
from execution.engine import ExecutionEngine
from execution.ports import ExecutionResult, PlaceResult

ROOT = Path(__file__).resolve().parents[1]


def _order(ticker, brokers=("Public",), action="buy", **over):
    return Order(action=action, quantity=1, ticker=ticker, price=None, brokers=tuple(brokers), **over)


def _submit(orders, engine, *, messages=None, stop=True, dry_run=False, on_executed=None,
            initialized=None, emit=None, store_path=":memory:"):
    async def init_sessions(brokers):
        if initialized is not None:
            initialized.append((list(brokers), list(engine.call_order)))

    return asyncio.run(
        submit_orders(
            orders,
            engine=engine,
            init_sessions=init_sessions,
            store_path=store_path,
            dry_run=dry_run,
            emit=emit or (messages.append if messages is not None else (lambda m: None)),
            stop_on_rejection=stop,
            on_executed=on_executed,
        )
    )


def _rejection(reason="breaker_open", detail="circuit open"):
    return ExecutionResult.rejected("p", False, reason, detail)


def _failed_legs(ticker, brokers, reason="broker_error", detail="insufficient funds"):
    return ExecutionResult(
        proposal_id="p", dry_run=False, ticker=ticker, side="buy", qty=1,
        legs=tuple(
            PlaceResult(broker=b, account_id="primary", ok=False, dry_run=False,
                        idempotency_key=f"k-{b}", reason=reason, detail=detail)
            for b in brokers
        ),
    )


def _discovery_skip(broker="Fennel"):
    return {
        "proposal_id": "p1", "estimated_usd": 0.0, "leg_count": 1,
        "accounts_by_broker": {"Public": ["primary"]},
        "skipped_brokers": [
            {"broker": broker, "account_id": "", "reason": "account_discovery_failed",
             "detail": f"{broker}: spec is account_scoped but session "
             "yielded no real account_ids"}
        ],
    }


# --------------------------------------------------------------------------
# The fake keeps the real engine's signatures.
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method",
    [
        "validate_targets",
        "propose_order",
        "execute_order",
        "withdraw_proposal",
        "get_holdings",
        "read_holdings",
        "account_scoped",
    ],
)
def test_fake_engine_methods_take_the_real_engines_parameters(method):
    def shape(fn):
        params = list(inspect.signature(fn).parameters.values())[1:]  # drop self
        return [(p.name, p.kind, p.default) for p in params]

    assert shape(getattr(FakeEngine, method)) == shape(getattr(ExecutionEngine, method))


# --------------------------------------------------------------------------
# Order of operations.
# --------------------------------------------------------------------------
def test_a_refusal_withdraws_the_proposals_made_before_it():
    """Left standing, they hold the budget a resubmit of the same orders needs."""
    engine = FakeEngine(proposals=[None, GateError("no limit price")])
    with pytest.raises(OrderRefused):
        _submit([_order("AAA"), _order("BAD"), _order("CCC")], engine)
    assert engine.calls_to("withdraw_proposal") == [{"proposal_id": "p1"}]
    assert engine.calls_to("execute_order") == []


def test_sessions_are_initialized_once_for_every_broker_before_any_engine_call():
    engine = FakeEngine()
    initialized: list = []
    _submit([_order("TSLA", ["Robinhood"]), _order("AAPL", ["Public", "Robinhood"])],
            engine, initialized=initialized)

    assert initialized == [(["Public", "Robinhood"], [])]


def test_every_order_is_proposed_before_any_executes():
    engine = FakeEngine()
    _submit([_order("TSLA", ["Robinhood"]), _order("AAPL")], engine)

    assert [c for c in engine.call_order if c != "validate_targets"] == [
        "propose_order", "propose_order", "execute_order", "execute_order",
    ]


def test_a_gate_refusal_stops_the_run_before_anything_executes():
    engine = FakeEngine(proposals=[None, GateError("frozen ticker")])
    with pytest.raises(OrderRefused) as excinfo:
        _submit([_order("TSLA"), _order("AAPL")], engine)

    assert excinfo.value.order.ticker == "AAPL"
    assert isinstance(excinfo.value.cause, GateError)
    assert engine.calls_to("execute_order") == []


def test_an_order_failing_preflight_everywhere_is_never_proposed():
    engine = FakeEngine(preflight_failures={"Public": "no shares"})
    submission = _submit([_order("TSLA")], engine)

    assert engine.calls_to("propose_order") == []
    assert submission.proposed == []
    assert [s.as_dict() for s in submission.validation_skipped] == [
        {"broker": "Public", "reason": "no shares"}
    ]


def test_on_executed_runs_after_each_order_before_the_next_executes():
    engine = FakeEngine()
    seen: list = []

    def on_executed(outcome):
        seen.append((outcome.index, len(engine.calls_to("execute_order"))))

    _submit([_order("TSLA"), _order("AAPL")], engine, on_executed=on_executed)

    assert seen == [(0, 1), (1, 2)]


def test_the_ledger_is_written_after_every_order_has_executed(tmp_path):
    """Recording a buy reads holdings; done between executes, it would let
    the later orders' proposals age toward expiry."""
    from rsa_domain.service import RsaService

    db = str(tmp_path / "ledger.sqlite3")
    engine = FakeEngine()
    _submit(
        [_order("TSLA", split_ratio="1:10"), _order("AAPL", split_ratio="1:10")],
        engine,
        store_path=db,
    )

    order = engine.call_order
    assert order.index("read_holdings") > max(
        i for i, name in enumerate(order) if name == "execute_order"
    )
    assert [t.ticker for t in RsaService(db).status().trades] == ["AAPL", "TSLA"]


def test_a_buy_placed_before_a_later_order_raised_is_still_recorded(tmp_path):
    from rsa_domain.service import RsaService

    db = str(tmp_path / "ledger.sqlite3")
    engine = FakeEngine(executions=[None, RuntimeError("proposal store unreachable")])
    with pytest.raises(RuntimeError):
        _submit(
            [_order("TSLA", split_ratio="1:10"), _order("AAPL", split_ratio="1:10")],
            engine,
            store_path=db,
        )

    assert [t.ticker for t in RsaService(db).status().trades] == ["TSLA"]


def test_dry_run_is_announced_once_and_bound_end_to_end():
    engine = FakeEngine()
    messages: list[str] = []
    submission = _submit([_order("TSLA")], engine, messages=messages, dry_run=True)

    assert messages.count(DRY_RUN_BANNER) == 1
    assert engine.calls_to("propose_order")[0]["dry_run"] is True
    assert engine.calls_to("execute_order")[0]["dry_run"] is True
    assert submission.dry_run is True


# --------------------------------------------------------------------------
# Execute-time rejection: one policy, chosen by the surface.
# --------------------------------------------------------------------------
def test_stop_on_rejection_leaves_later_orders_unexecuted():
    engine = FakeEngine(executions=[_rejection()])
    submission = _submit([_order("TSLA"), _order("AAPL")], engine, stop=True)

    assert len(engine.calls_to("execute_order")) == 1
    assert submission.rejection is submission.outcomes[0]
    assert not submission.outcomes[1].executed
    assert submission.completed == []


def test_continue_on_rejection_executes_the_orders_after_it():
    engine = FakeEngine(executions=[_rejection(), None])
    messages: list[str] = []
    submission = _submit(
        [_order("TSLA", ["Robinhood"]), _order("AAPL", ["Public", "Fennel"])],
        engine, messages=messages, stop=False,
    )

    assert len(engine.calls_to("execute_order")) == 2
    results = submission.results()
    assert (results["successful"], results["failed"]) == (2, 1)
    rejected = results["statuses"][0]
    assert rejected["failed"] == ["Robinhood"]
    assert (rejected["reason"], rejected["detail"]) == ("breaker_open", "circuit open")
    assert any("rejected by enforcement gate" in m for m in messages)


# --------------------------------------------------------------------------
# Progress lines.
# --------------------------------------------------------------------------
def test_a_failing_progress_sink_never_aborts_the_run():
    engine = FakeEngine(
        proposals=[_discovery_skip(), None], preflight_failures={"Robinhood": "no shares"}
    )

    def boom(_message):
        raise RuntimeError("panel is gone")

    submission = _submit(
        [_order("TSLA", ["Public", "Robinhood"]), _order("AAPL")], engine, emit=boom
    )

    assert len(submission.completed) == 2
    assert len(submission.discovery_skipped) == 1
    assert [s.broker for s in submission.validation_skipped] == ["Robinhood"]


def test_a_preflight_skip_is_reported_with_its_reason():
    engine = FakeEngine(preflight_failures={"Robinhood": "Insufficient shares (0 available)"})
    messages: list[str] = []
    _submit([_order("TSLA", ["Public", "Robinhood"])], engine, messages=messages)

    assert "[preflight] ⚠ Robinhood: Insufficient shares (0 available)" in messages


def test_each_leg_is_reported_with_why_it_failed():
    engine = FakeEngine(executions=[_failed_legs("TSLA", ["Robinhood"])])
    messages: list[str] = []
    _submit([_order("TSLA", ["Robinhood"])], engine, messages=messages)

    assert "✗ Robinhood: broker_error - insufficient funds" in messages


def test_a_failed_leg_with_no_reason_reads_failed_without_none():
    engine = FakeEngine(executions=[_failed_legs("TSLA", ["Robinhood"], reason=None, detail=None)])
    messages: list[str] = []
    _submit([_order("TSLA", ["Robinhood"])], engine, messages=messages)

    assert "✗ Robinhood: failed" in messages
    assert not any("None" in m for m in messages)


def test_a_placed_leg_is_reported():
    messages: list[str] = []
    _submit([_order("TSLA", ["Public", "Robinhood"])], FakeEngine(), messages=messages)

    assert "✓ Public: placed" in messages
    assert "✓ Robinhood: placed" in messages


def test_a_discovery_skip_is_reported_with_the_order_it_sat_out():
    engine = FakeEngine(proposals=[_discovery_skip()])
    messages: list[str] = []
    submission = _submit([_order("KAPA", action="sell")], engine, messages=messages)

    lines = [m for m in messages if "[discovery]" in m]
    assert len(lines) == 1
    assert all(word in lines[0] for word in ("Fennel", "SELL", "KAPA", "account_scoped"))
    assert [s.broker for s in submission.discovery_skipped] == ["Fennel"]


def test_gate_account_skips_are_not_discovery_skips():
    proposal = _discovery_skip()
    proposal["skipped_brokers"] = [
        {"broker": "Robinhood", "account_id": "acct", "reason": "insufficient_settled_cash"}
    ]
    engine = FakeEngine(proposals=[proposal])
    messages: list[str] = []
    submission = _submit([_order("TSLA")], engine, messages=messages)

    assert submission.discovery_skipped == []
    assert not any("[discovery]" in m for m in messages)


# --------------------------------------------------------------------------
# One flow: no surface talks to the engine's order methods itself.
# --------------------------------------------------------------------------
def test_only_the_submission_flow_proposes_or_executes_orders():
    surfaces = [
        ROOT / "src" / "main.py",
        *sorted((ROOT / "src" / "cli").glob("*.py")),
        *sorted((ROOT / "src" / "tui").glob("*.py")),
        *sorted((ROOT / "src" / "orders").glob("*.py")),
        ROOT / "src" / "agentic" / "cli.py",
    ]
    flow = ROOT / "src" / "orders" / "submission.py"
    callers = [
        path.relative_to(ROOT).as_posix()
        for path in surfaces
        if re.search(r"\.(propose_order|execute_order)\(", path.read_text(encoding="utf-8"))
    ]
    assert callers == [flow.relative_to(ROOT).as_posix()]
