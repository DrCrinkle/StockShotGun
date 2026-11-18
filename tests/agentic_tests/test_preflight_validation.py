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
from harness import make_core


@pytest.fixture
def engine(tmp_path: Path) -> ExecutionEngine:
    core = make_core(tmp_path)
    return ExecutionEngine(
        broker_servers={},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )


def test_no_validate_fn_passes_through(engine: ExecutionEngine):
    engine.validators = {}
    validated, skipped = asyncio.run(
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

    validated, skipped = asyncio.run(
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

    validated, skipped = asyncio.run(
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

    validated, skipped = asyncio.run(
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
    # Each validator only returns once BOTH have started. Run one after the
    # other, the first would wait out the timeout and be skipped.
    async def run_both():
        both_started = asyncio.Barrier(2)

        async def fn(*a):
            await both_started.wait()
            return (True, "")

        engine.validators = {"A": fn, "B": fn}
        return await engine.validate_targets(
            selected_brokers=["A", "B"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
            timeout=2.0,
        )

    validated, skipped = asyncio.run(run_both())
    assert validated == ["A", "B"]
    assert skipped == []


def test_engine_resolves_each_brokers_validate_fn_itself(tmp_path: Path):
    """Surfaces no longer hand the engine a validate map: the engine built
    from the registry carries one validator per broker spec that has one."""
    from brokers import registry

    core = make_core(tmp_path)
    engine = ExecutionEngine.from_all_brokers(core=core)

    expected = {s.name for s in registry.enabled_specs() if s.validate}
    assert set(engine.validators) == expected
    assert expected, "the registry should declare at least one validate fn"


def test_every_refusal_reason_is_normalized_by_the_engine(engine: ExecutionEngine):
    # Brokers return or raise their raw message; the engine alone makes it
    # one line of at most PREFLIGHT_REASON_LIMIT characters.
    from execution.engine import PREFLIGHT_REASON_LIMIT

    long_line = "x" * (PREFLIGHT_REASON_LIMIT + 50)

    async def returns_raw(*a):
        return (False, f"\n  {long_line}\nsecond line")

    async def returns_blank(*a):
        return (False, "")

    async def raises_raw(*a):
        raise RuntimeError(f"{long_line}\nsecond line")

    engine.validators = {"Ret": returns_raw, "Blank": returns_blank, "Raise": raises_raw}
    _, skipped = asyncio.run(
        engine.validate_targets(
            selected_brokers=["Ret", "Blank", "Raise"],
            action="buy",
            quantity=1,
            ticker="TSLA",
            price=None,
        )
    )
    assert skipped == [
        ("Ret", long_line[:PREFLIGHT_REASON_LIMIT]),
        ("Blank", "validation failed"),
        ("Raise", long_line[:PREFLIGHT_REASON_LIMIT]),
    ]
