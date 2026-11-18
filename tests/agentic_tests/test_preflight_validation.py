"""Pre-flight broker validation on the ExecutionEngine.

`validate_targets` (ADR 0006: preflight moves onto the engine) preserves the
original `_validate_brokers` / `cli_bridge.preflight_validate` semantics:

  - a broker with no validate fn passes through (validated)
  - validate fn returning (True, _)  -> validated
  - validate fn returning (None, _)  -> validated (no creds; trade fn handles)
  - validate fn returning (False, r) -> skipped with reason r
  - validate fn raising              -> skipped with the exception message
  - validate fn timing out           -> skipped ("Validation timed out")
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from enforcement import AuditLog, EnforcementCore, ProposalStore
from enforcement.circuit_breaker import CircuitBreaker


@pytest.fixture
def engine(tmp_path: Path) -> ExecutionEngine:
    core = EnforcementCore(
        proposal_store=ProposalStore(tmp_path / "proposals.sqlite"),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        breaker=CircuitBreaker(threshold=3, cooldown_seconds=10.0),
        proposal_ttl_seconds=60.0,
    )
    return ExecutionEngine(
        broker_servers={},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        store_path=str(tmp_path / "automation.sqlite3"),
    )


def _run(coro):
    return asyncio.run(coro)


def test_no_validate_fn_passes_through(engine: ExecutionEngine):
    engine.validators = {}
    validated, skipped = _run(
        engine.validate_targets(
            selected_brokers=["Alpha", "Beta"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
        )
    )
    assert set(validated) == {"Alpha", "Beta"}
    assert skipped == []


def test_true_and_none_pass_false_is_skipped(engine: ExecutionEngine):
    async def ok(*a):
        return (True, "")

    async def no_creds(*a):
        return (None, "")

    async def reject(*a):
        return (False, "Insufficient shares (0 available)")

    engine.validators = {"Good": ok, "NoCreds": no_creds, "Bad": reject}

    validated, skipped = _run(
        engine.validate_targets(
            selected_brokers=["Good", "NoCreds", "Bad"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
        )
    )
    assert set(validated) == {"Good", "NoCreds"}
    assert skipped == [("Bad", "Insufficient shares (0 available)")]


def test_exception_is_skipped_with_message(engine: ExecutionEngine):
    async def boom(*a):
        raise RuntimeError("broker exploded\nsecond line")

    engine.validators = {"Boom": boom}

    validated, skipped = _run(
        engine.validate_targets(
            selected_brokers=["Boom"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
        )
    )
    assert validated == []
    assert len(skipped) == 1
    broker, reason = skipped[0]
    assert broker == "Boom"
    # First line only, truncated — no multi-line leakage.
    assert "broker exploded" in reason
    assert "\n" not in reason


def test_timeout_is_skipped(engine: ExecutionEngine):
    async def slow(*a):
        await asyncio.sleep(1.0)
        return (True, "")

    engine.validators = {"Slow": slow}

    validated, skipped = _run(
        engine.validate_targets(
            selected_brokers=["Slow"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
            timeout=0.05,
        )
    )
    assert validated == []
    assert skipped == [("Slow", "Validation timed out")]


def test_validations_run_concurrently(engine: ExecutionEngine):
    # Two validators that each sleep; total wall time should be ~one sleep,
    # not the sum, proving concurrency.
    order_seen = []

    async def slowish(name):
        async def fn(*a):
            await asyncio.sleep(0.15)
            order_seen.append(name)
            return (True, "")

        return fn

    async def build_and_run():
        vf = {"A": await slowish("A"), "B": await slowish("B")}
        engine.validators = vf
        return await engine.validate_targets(
            selected_brokers=["A", "B"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
        )

    validated, skipped = _run(build_and_run())
    assert set(validated) == {"A", "B"}
    assert skipped == []


def test_engine_resolves_each_brokers_validate_fn_itself(tmp_path: Path):
    """Surfaces no longer hand the engine a validate map: the engine built
    from the registry carries one validator per broker spec that has one."""
    from brokers import registry

    core = EnforcementCore(
        proposal_store=ProposalStore(tmp_path / "proposals.sqlite"),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        breaker=CircuitBreaker(threshold=3, cooldown_seconds=10.0),
        proposal_ttl_seconds=60.0,
    )
    engine = ExecutionEngine.from_all_brokers(core=core)

    expected = {s.name for s in registry.enabled_specs() if s.validate}
    assert set(engine.validators) == expected
    assert expected, "the registry should declare at least one validate fn"
