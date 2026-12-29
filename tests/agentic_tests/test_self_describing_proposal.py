"""ADR 0005 — the Proposal is self-describing; the router-side intent cache is gone.

These tests pin the two behaviors that the cache deletion makes true:

1. execute works against a FRESH ExecutionEngine that never saw the propose call — proving
   the params come from the durable ProposalStore, not in-process memory.
2. execute enforces that the caller's dry_run matches the proposal's minted
   dry_run, rather than silently flipping the order's mode.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from execution.in_process import InProcessBroker
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from enforcement import EnforcementCore
from harness import logging_broker, make_core


def _router(core: EnforcementCore, log: list[Any]) -> ExecutionEngine:
    specs = [logging_broker("FakeA", log), logging_broker("FakeB", log)]
    servers = {s.name: InProcessBroker(s, core=core) for s in specs}
    return ExecutionEngine(broker_servers=servers, core=core, provider=PermissiveAccountStatusProvider())


def test_execute_works_on_fresh_router_with_no_in_memory_state(tmp_path: Path):
    """Propose on one ExecutionEngine, execute on a DIFFERENT ExecutionEngine that shares only the
    durable store."""
    core = make_core(tmp_path)
    log_a: list[Any] = []
    proposer = _router(core, log_a)
    proposal = asyncio.run(
        proposer.propose_order(
            ticker="TSLA", qty=2.0, side="buy",
            brokers=["FakeA", "FakeB"], price=5.0, dry_run=False,
        )
    )

    # A brand-new ExecutionEngine instance — no shared in-memory cache, only the store.
    log_b: list[Any] = []
    executor = _router(core, log_b)
    result = asyncio.run(
        executor.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()

    assert result["success_count"] == 2
    assert result["failure_count"] == 0
    assert {entry[0] for entry in log_b} == {"FakeA", "FakeB"}
    # The order params were recovered from the store, not re-supplied.
    assert result["ticker"] == "TSLA"
    assert result["qty"] == 2.0
    assert result["side"] == "buy"


def test_execute_dry_run_mismatch_is_rejected(tmp_path: Path):
    """A proposal minted dry_run=True cannot be executed live (and vice versa);
    execute rejects the mismatch explicitly instead of failing every leg with an
    opaque intent_mismatch."""
    core = make_core(tmp_path)
    log: list[Any] = []
    router = _router(core, log)
    proposal = asyncio.run(
        router.propose_order(
            ticker="TSLA", qty=1.0, side="buy",
            brokers=["FakeA"], price=5.0, dry_run=True,
        )
    )
    result = asyncio.run(
        router.execute_order(proposal_id=proposal["proposal_id"], dry_run=False)
    ).as_dict()
    assert result["rejected"] is True
    assert result["reason"] == "dry_run_mismatch"
    assert log == []  # never reached the broker
