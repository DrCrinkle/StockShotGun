"""ADR-0006 step-0 characterization ("golden") tests for the main CLI trade path.

These LOCK the *current* observable behavior of `cli.trade.run_trade` so that
when ADR 0006 (Execution Engine as Core) repoints the CLI through the engine,
the behavior changes show up as intentional, reviewable diffs rather than silent
regressions.

What is pinned here:
  * the `--mock-brokers` result envelope (shape + exit code) — unchanged by
    ADR 0006 Task 3.
  * the `--dry-run` branch is now a FULL-PIPELINE REHEARSAL (ADR 0006 Task 3):
    it flows through the same `engine.propose_order` / `engine.execute_order`
    path as a live order, with `dry_run=True` bound end to end. The old
    credentials-only readiness short-circuit is retired.
  * multi-account fan-out: a mocked engine returning legs across more than one
    account per broker renders per-LEG counts/labels (ADR 0001 finally holding
    for the main CLI).

Harness mirrors tests/agentic/test_preflight_integration.py: import run_trade,
drive it in-process with SimpleNamespace args/context, assert on (exit_code, data).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import cli.trade as trade_mod
from cli.trade import run_trade
from cli_runtime import ExitCode
from execution.engine import AccountTargetError


def _run(coro):
    return asyncio.run(coro)


async def _some_trade(*a):
    return True


@pytest.fixture
def two_brokers(monkeypatch):
    """Register two trade-capable brokers in the handler's registry view."""
    monkeypatch.setattr(
        trade_mod,
        "BROKER_FUNCTIONS",
        {
            "Public": {"trade": _some_trade},
            "Robinhood": {"trade": _some_trade},
        },
    )


def _ctx(**over):
    base = dict(output_format="json", mock_brokers=False, dry_run=False)
    base.update(over)
    return SimpleNamespace(**base)


# --------------------------------------------------------------------------
# Mock path — locks the _mock_batch_results envelope exactly.
# --------------------------------------------------------------------------
def test_mock_buy_envelope_is_pinned(two_brokers):
    args = SimpleNamespace(
        action="buy", quantity=10, ticker="TSLA", price=None,
        broker=["Public", "Robinhood"],
    )
    exit_code, data = _run(run_trade(args, parser=None, context=_ctx(mock_brokers=True)))

    assert exit_code == ExitCode.SUCCESS
    assert data == {
        "mock": True,
        "order": {
            "action": "buy",
            "quantity": 10,
            "ticker": "TSLA",
            "price": None,
            "selected_brokers": ["Public", "Robinhood"],
        },
        "results": {
            "successful": 2,
            "failed": 0,
            "skipped": 0,
            "statuses": [
                {"successful": ["Public", "Robinhood"], "failed": [], "skipped": []}
            ],
        },
        "messages": ["Mock mode: no live broker calls were executed"],
    }


def test_mock_sell_with_limit_price_is_pinned(two_brokers):
    args = SimpleNamespace(
        action="sell", quantity=5, ticker="AAPL", price=175.5,
        broker=["Public"],
    )
    exit_code, data = _run(run_trade(args, parser=None, context=_ctx(mock_brokers=True)))

    assert exit_code == ExitCode.SUCCESS
    assert data["order"] == {
        "action": "sell",
        "quantity": 5,
        "ticker": "AAPL",
        "price": 175.5,
        "selected_brokers": ["Public"],
    }
    # One leg per broker name — the current "primary"-only fan-out (ADR 0006 #1).
    assert data["results"]["statuses"] == [
        {"successful": ["Public"], "failed": [], "skipped": []}
    ]


# --------------------------------------------------------------------------
# Dry-run path — locks "full pipeline rehearsal" (ADR 0006 Task 3).
# --------------------------------------------------------------------------
class _StubEngine:
    """Records propose/execute calls; returns a canned single-leg execution."""

    store_path = ":memory:"

    def __init__(self, proposal=None, execution=None):
        self.propose_calls: list[dict] = []
        self.execute_calls: list[dict] = []
        self._proposal = proposal or {
            "proposal_id": "prop-1",
            "estimated_usd": 1.0,
            "leg_count": 2,
            "accounts_by_broker": {"Public": ["primary"], "Robinhood": ["primary"]},
            "skipped_brokers": [],
        }
        self._execution = execution or {
            "ticker": "XYZ",
            "side": "buy",
            "qty": 1,
            "dry_run": True,
            "results": [
                {"broker": "Public", "account_id": "primary", "ok": True,
                 "dry_run": True, "idempotency_key": "k1", "reason": None, "detail": "dry-run ok"},
                {"broker": "Robinhood", "account_id": "primary", "ok": True,
                 "dry_run": True, "idempotency_key": "k2", "reason": None, "detail": "dry-run ok"},
            ],
            "success_count": 2,
            "failure_count": 0,
        }

    async def validate_targets(self, **kwargs):
        return list(kwargs["selected_brokers"]), []

    async def propose_order(self, **kwargs):
        self.propose_calls.append(kwargs)
        return self._proposal

    async def execute_order(self, **kwargs):
        self.execute_calls.append(kwargs)
        return self._execution


@pytest.fixture
def stub_session_init(monkeypatch):
    async def fake_init(brokers):
        return None

    monkeypatch.setattr(
        trade_mod, "session_manager",
        SimpleNamespace(initialize_selected_sessions=fake_init),
    )


def test_dry_run_is_full_pipeline_rehearsal(two_brokers, stub_session_init, monkeypatch):
    engine = _StubEngine()

    async def fake_get_engine():
        return engine

    trade_called: list = []

    async def spy_trade(*a, **kw):
        trade_called.append((a, kw))
        return True

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)
    monkeypatch.setattr(
        trade_mod, "BROKER_FUNCTIONS",
        {
            "Public": {"trade": spy_trade},
            "Robinhood": {"trade": spy_trade},
        },
    )

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="XYZ", price=None,
        broker=["Public", "Robinhood"],
    )
    exit_code, data = _run(run_trade(args, parser=None, context=_ctx(dry_run=True)))

    # Full pipeline: propose AND execute both ran, both bound to dry_run=True.
    assert len(engine.propose_calls) == 1
    assert engine.propose_calls[0]["dry_run"] is True
    assert len(engine.execute_calls) == 1
    assert engine.execute_calls[0]["dry_run"] is True
    assert engine.execute_calls[0]["proposal_id"] == "prop-1"

    # No broker trade function was ever invoked directly — the engine's
    # in-process broker port simulated the dry-run leg, not the CLI.
    assert trade_called == []

    assert exit_code == ExitCode.SUCCESS
    assert data["dry_run"] is True
    assert data["results"]["successful"] == 2
    assert data["results"]["failed"] == 0
    # Rehearsal labeling is visible in the rendered envelope.
    assert any(
        "DRY RUN" in m and "rehearsal" in m.lower() for m in data.get("messages", [])
    )


def test_multi_account_fan_out_renders_per_leg(two_brokers, stub_session_init, monkeypatch):
    proposal = {
        "proposal_id": "prop-multi",
        "estimated_usd": 3.0,
        "leg_count": 3,
        "accounts_by_broker": {"Robinhood": ["taxable", "ira"], "Public": ["primary"]},
        "skipped_brokers": [],
    }
    execution = {
        "ticker": "TSLA",
        "side": "buy",
        "qty": 1,
        "dry_run": False,
        "results": [
            {"broker": "Robinhood", "account_id": "taxable", "ok": True,
             "dry_run": False, "idempotency_key": "k1", "reason": None, "detail": "placed"},
            {"broker": "Robinhood", "account_id": "ira", "ok": True,
             "dry_run": False, "idempotency_key": "k2", "reason": None, "detail": "placed"},
            {"broker": "Public", "account_id": "primary", "ok": True,
             "dry_run": False, "idempotency_key": "k3", "reason": None, "detail": "placed"},
        ],
        "success_count": 3,
        "failure_count": 0,
    }
    engine = _StubEngine(proposal=proposal, execution=execution)

    async def fake_get_engine():
        return engine

    async def some_trade(*a):
        return True

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)
    monkeypatch.setattr(
        trade_mod, "BROKER_FUNCTIONS",
        {
            "Public": {"trade": some_trade},
            "Robinhood": {"trade": some_trade},
        },
    )

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="TSLA", price=None,
        broker=["Public", "Robinhood"],
    )
    exit_code, data = _run(run_trade(args, parser=None, context=_ctx(dry_run=False)))

    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 3
    assert data["results"]["failed"] == 0
    assert data["results"]["statuses"][0]["successful"] == [
        "Robinhood:taxable", "Robinhood:ira", "Public",
    ]


# --------------------------------------------------------------------------
# Execute-time rejection — must NOT read as success (proposal expired,
# dry_run mismatch, proposal not found).
# --------------------------------------------------------------------------
def test_execute_rejection_is_not_success(two_brokers, stub_session_init, monkeypatch):
    execution = {
        "proposal_id": "prop-1",
        "dry_run": False,
        "results": [],
        "success_count": 0,
        "failure_count": 0,
        "rejected": True,
        "reason": "proposal_not_found",
        "detail": "no proposal with id prop-1",
    }
    engine = _StubEngine(execution=execution)

    async def fake_get_engine():
        return engine

    async def some_trade(*a):
        return True

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)
    monkeypatch.setattr(
        trade_mod, "BROKER_FUNCTIONS",
        {
            "Public": {"trade": some_trade},
            "Robinhood": {"trade": some_trade},
        },
    )

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="XYZ", price=None,
        broker=["Public", "Robinhood"],
    )

    with pytest.raises(trade_mod.CliRuntimeError) as excinfo:
        _run(run_trade(args, parser=None, context=_ctx(dry_run=False)))

    assert excinfo.value.exit_code == ExitCode.FULL_BROKER_FAILURE
    assert excinfo.value.exit_code != ExitCode.SUCCESS


# --------------------------------------------------------------------------
# Dry-run + no ready brokers — dry-run and live must agree on exit code
# (rehearsal-world equivalent of the deleted
# test_dry_run_no_ready_brokers_maps_to_credential_exit, which pinned the
# old credentials-only readiness short-circuit. That path is retired by ADR
# 0006 Task 3; pre-flight validation is now the single gate for both dry-run
# and live. Mirrors
# tests/agentic/test_preflight_integration.py::test_all_brokers_failing_skips_gate_entirely.)
# --------------------------------------------------------------------------
def test_dry_run_no_ready_brokers_matches_live_exit_code(stub_session_init, monkeypatch):
    async def bad_validate(*a):
        return (False, "nope")

    def _make_engine():
        engine = _StubEngine()

        async def validate_targets_all_fail(**kwargs):
            return [], [(b, "nope") for b in kwargs["selected_brokers"]]

        engine.validate_targets = validate_targets_all_fail
        return engine

    monkeypatch.setattr(
        trade_mod, "BROKER_FUNCTIONS",
        {"Public": {"trade": _some_trade, "validate": bad_validate}},
    )

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="XYZ", price=None, broker=["Public"],
    )

    # Live path: no brokers survive pre-flight -> propose_order never called.
    live_engine = _make_engine()

    async def fake_get_engine_live():
        return live_engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine_live)
    exit_code_live, data_live = _run(
        run_trade(args, parser=None, context=_ctx(dry_run=False))
    )
    assert live_engine.propose_calls == []
    assert data_live["results"]["successful"] == 0

    # Dry-run path: same pre-flight gate, same outcome — no brokers survive,
    # so propose/execute never run even under rehearsal.
    dry_engine = _make_engine()

    async def fake_get_engine_dry():
        return dry_engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine_dry)
    exit_code_dry, data_dry = _run(
        run_trade(args, parser=None, context=_ctx(dry_run=True))
    )
    assert dry_engine.propose_calls == []
    assert data_dry["results"]["successful"] == 0

    # Dry-run and live now agree on the exit code (both hit the same
    # pre-flight-exhausted branch) — this is the behavior ADR 0006 Task 3
    # unified; assert the SAME constant, not just "both non-success".
    assert exit_code_dry == exit_code_live
    assert exit_code_live == ExitCode.CONFIG_CREDENTIAL_MISSING


# --------------------------------------------------------------------------
# --account naming an untargetable broker (account-scoped-brokers plan,
# ruling R11) — engine.propose_order raises AccountTargetError when the
# operator names an account on a broker whose trade fn cannot target one yet
# (every broker except Fennel, today). This must surface as a clean
# operator-facing rejection (ExitCode.INVALID_ARGS), not as
# ExitCode.INTERNAL_ERROR — an internal-error exit tells the operator the
# tool is broken when in fact their input was rejected at pre-flight, before
# any proposal or token was minted.
# --------------------------------------------------------------------------
def test_account_target_error_is_invalid_args_not_internal_error(
    two_brokers, stub_session_init, monkeypatch
):
    class _RejectingEngine:
        def __init__(self):
            self.propose_calls: list[dict] = []

        async def validate_targets(self, **kwargs):
            return list(kwargs["selected_brokers"]), []

        async def propose_order(self, **kwargs):
            self.propose_calls.append(kwargs)
            raise AccountTargetError(
                "--account is not supported for Public yet: their trade "
                "functions place across every account at once. Omit "
                "--account for these brokers to use all of their accounts "
                "(ADR 0007, migration pending)."
            )

    engine = _RejectingEngine()

    async def fake_get_engine():
        return engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="XYZ", price=None,
        broker=["Public"], account=["Public:nope"],
    )

    with pytest.raises(trade_mod.CliRuntimeError) as excinfo:
        _run(run_trade(args, parser=None, context=_ctx(dry_run=True)))

    # A proposal was attempted (so the accounts kwarg did reach the engine)
    # but never minted — the rejection happened before any token existed.
    assert len(engine.propose_calls) == 1
    assert engine.propose_calls[0]["accounts"] == {"Public": ["nope"]}

    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert excinfo.value.exit_code != ExitCode.INTERNAL_ERROR
    assert "Public" in str(excinfo.value)


# --------------------------------------------------------------------------
# `--account` implies `--broker` (final review R23). Without this,
# `./stockshotgun buy 1 KAPA --account Fennel:acct0001` narrowed Fennel to one
# account and left the other thirteen brokers at FULL fan-out — minting a
# confirmation token for the whole estate off a flag that reads as "one
# account". The implication lives here, at the CLI, because the engine helper
# `filter_accounts_by_selection` is handed an already-resolved broker set (see
# its test in tests/test_account_scoped_guards.py for the boundary).
# --------------------------------------------------------------------------
def test_account_without_broker_targets_only_the_named_broker(
    stub_session_init, monkeypatch
):
    engine = _StubEngine(
        proposal={
            "proposal_id": "prop-scoped",
            "estimated_usd": 1.0,
            "leg_count": 1,
            "accounts_by_broker": {"Fennel": ["acct0001"]},
            "skipped_brokers": [],
        }
    )

    async def fake_get_engine():
        return engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)
    monkeypatch.setattr(
        trade_mod, "BROKER_FUNCTIONS",
        {
            "Fennel": {"trade": _some_trade},
            "Public": {"trade": _some_trade},
            "Robinhood": {"trade": _some_trade},
        },
    )
    # `BrokerConfig.get_all_brokers()` is the "no --broker" fallback this must
    # NOT take. Make it loud: if the implication is missing, all three brokers
    # land in the proposal.
    monkeypatch.setattr(
        trade_mod, "BrokerConfig",
        SimpleNamespace(get_all_brokers=lambda: ["Fennel", "Public", "Robinhood"]),
    )

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="KAPA", price=None,
        broker=None, account=["Fennel:acct0001"],
    )
    _run(run_trade(args, parser=None, context=_ctx(dry_run=True)))

    assert len(engine.propose_calls) == 1
    assert engine.propose_calls[0]["brokers"] == ["Fennel"]
    assert engine.propose_calls[0]["accounts"] == {"Fennel": ["acct0001"]}


def test_account_naming_a_broker_outside_broker_flag_is_rejected(
    stub_session_init, monkeypatch
):
    """Both flags given and disagreeing is an ERROR, not a silent union (which
    would widen the order past what the operator named) and not a silent drop
    (which would narrow it). Neither is the CLI's call to make."""
    engine = _StubEngine()

    async def fake_get_engine():
        return engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)
    monkeypatch.setattr(
        trade_mod, "BROKER_FUNCTIONS",
        {"Fennel": {"trade": _some_trade}, "Public": {"trade": _some_trade}},
    )

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="KAPA", price=None,
        broker=["Public"], account=["Fennel:acct0001"],
    )
    with pytest.raises(trade_mod.CliRuntimeError) as excinfo:
        _run(run_trade(args, parser=None, context=_ctx(dry_run=True)))

    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "Fennel" in str(excinfo.value)
    # Rejected before anything was proposed — no token exists for this order.
    assert engine.propose_calls == []


# --------------------------------------------------------------------------
# Account-discovery skips (final review R22). The engine drops a broker whose
# `multi_account=True` session yields no real account_ids and reports it in
# `propose_order`'s `skipped_brokers`. The operator has to SEE that, or a buy
# reads as complete while a broker silently sat it out.
# --------------------------------------------------------------------------
def test_discovery_skip_is_surfaced_in_the_envelope(
    two_brokers, stub_session_init, monkeypatch
):
    engine = _StubEngine(
        proposal={
            "proposal_id": "prop-skip",
            "estimated_usd": 1.0,
            "leg_count": 1,
            "accounts_by_broker": {"Public": ["primary"]},
            "skipped_brokers": [
                {
                    "broker": "Robinhood",
                    "account_id": "",
                    "reason": "account_discovery_failed",
                    "detail": "Robinhood: spec sets multi_account=True but ...",
                }
            ],
        },
        execution={
            "ticker": "KAPA", "side": "buy", "qty": 1, "dry_run": False,
            "results": [
                {"broker": "Public", "account_id": "primary", "ok": True,
                 "dry_run": False, "idempotency_key": "k1", "reason": None,
                 "detail": "placed"},
            ],
            "success_count": 1,
            "failure_count": 0,
        },
    )

    async def fake_get_engine():
        return engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="KAPA", price=None,
        broker=["Public", "Robinhood"],
    )
    exit_code, data = _run(run_trade(args, parser=None, context=_ctx(dry_run=False)))

    # The surviving broker's leg went through untouched.
    assert data["results"]["successful"] == 1
    # ...and the skipped one is named, with its reason, in the envelope and in
    # the per-order skipped list.
    assert data["discovery_skipped"] == [
        {
            "broker": "Robinhood",
            "reason": "Robinhood: spec sets multi_account=True but ...",
        }
    ]
    assert data["results"]["skipped"] == 1
    assert "Robinhood" in data["results"]["statuses"][0]["skipped"]


def test_every_broker_skipped_at_discovery_is_not_success(
    two_brokers, stub_session_init, monkeypatch
):
    """A zero-leg proposal renders 0/0/0, which `compute_trade_exit_code` reads
    as SUCCESS (cli.common note 4). An order that placed nothing anywhere must
    never exit 0."""
    engine = _StubEngine(
        proposal={
            "proposal_id": "prop-empty",
            "estimated_usd": 0.0,
            "leg_count": 0,
            "accounts_by_broker": {},
            "skipped_brokers": [
                {"broker": b, "account_id": "", "reason": "account_discovery_failed",
                 "detail": f"{b}: no real account_ids"}
                for b in ("Public", "Robinhood")
            ],
        }
    )

    async def fake_get_engine():
        return engine

    monkeypatch.setattr(trade_mod, "get_engine", fake_get_engine)

    args = SimpleNamespace(
        action="buy", quantity=1, ticker="KAPA", price=None,
        broker=["Public", "Robinhood"],
    )
    with pytest.raises(trade_mod.CliRuntimeError) as excinfo:
        _run(run_trade(args, parser=None, context=_ctx(dry_run=False)))

    assert excinfo.value.exit_code != ExitCode.SUCCESS
    assert excinfo.value.exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert "Public" in str(excinfo.value)
    # Nothing was executed off the empty proposal.
    assert engine.execute_calls == []
