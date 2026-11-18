"""Builders shared by tests that drive the enforcement core and the engine.

Plain functions rather than fixtures so unittest.TestCase classes can use
them too.
"""

from __future__ import annotations

from pathlib import Path

from enforcement import AuditLog, EnforcementCore, ProposalStore
from enforcement.circuit_breaker import CircuitBreaker


def make_core(
    directory: Path,
    *,
    threshold: int = 3,
    cooldown_seconds: float = 10.0,
    proposal_ttl_seconds: float = 60.0,
) -> EnforcementCore:
    """An EnforcementCore whose proposal store and audit log live in
    `directory`, with explicit breaker settings so no SSG_* env var leaks in."""
    return EnforcementCore(
        proposal_store=ProposalStore(directory / "proposals.sqlite"),
        audit=AuditLog(directory / "audit.jsonl"),
        breaker=CircuitBreaker(threshold=threshold, cooldown_seconds=cooldown_seconds),
        proposal_ttl_seconds=proposal_ttl_seconds,
    )
