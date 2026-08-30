"""Guards that make the per-broker migration safe (ADR 0007).

`session_manager_accounts` returns the placeholder `["primary"]` whenever a
session has no `account_ids`. A broker whose flags flip before its session
populates real ids therefore produces one leg addressed to "primary", which the
dispatch guard rejects with a message that reads as a broker problem rather
than a migration problem. This fails it loudly at discovery instead.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from enforcement import AuditLog, EnforcementCore, ProposalStore  # noqa: E402
from enforcement.circuit_breaker import CircuitBreaker  # noqa: E402
from execution.in_process import (  # noqa: E402
    AccountDiscoveryError,
    BrokerMCPSpec,
    InProcessBroker,
)


def run(coro):
    import asyncio

    return asyncio.run(coro)


async def _placeholder_trade(side, qty, ticker, price):
    raise NotImplementedError("not exercised by these tests")


async def _placeholder_holdings(ticker=None):
    raise NotImplementedError("not exercised by these tests")


def _spec(**overrides) -> BrokerMCPSpec:
    """A minimal BrokerMCPSpec for the two flags under test.

    `BrokerMCPSpec` (src/execution/in_process.py) is the runtime spec
    `InProcessBroker` consumes — distinct from the registry's pure-data
    `BrokerSpec`. Its only mandatory fields are `name`, `trade_fn`,
    `holdings_fn`; everything else, including `multi_account` and
    `list_accounts_fn`, defaults.
    """
    base = BrokerMCPSpec(
        name="Test", trade_fn=_placeholder_trade, holdings_fn=_placeholder_holdings
    )
    return replace(base, **overrides)


class AccountDiscoveryGuardTest(unittest.TestCase):
    """`InProcessBroker(spec, core=...)` needs an EnforcementCore, but
    `list_accounts_at_broker` never touches it — a fresh temp-backed core per
    test just avoids each test defaulting to `EnforcementCore.from_default_paths()`
    (which would create `logs/proposals.sqlite` / `logs/audit.jsonl` relative
    to wherever pytest runs, same as every other BrokerMCPServer test avoids)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = EnforcementCore(
            proposal_store=ProposalStore(tmp_path / "proposals.sqlite"),
            audit=AuditLog(tmp_path / "audit.jsonl"),
            breaker=CircuitBreaker(),
        )

    def test_blind_broker_may_return_primary(self):
        async def accounts():
            return ["primary"]

        server = InProcessBroker(
            _spec(multi_account=False, list_accounts_fn=accounts), core=self.core
        )
        self.assertEqual(run(server.list_accounts_at_broker()), ["primary"])

    def test_multi_account_broker_returning_only_primary_raises(self):
        async def accounts():
            return ["primary"]

        server = InProcessBroker(
            _spec(
                name="Test",
                multi_account=True,
                account_scoped_trade=True,
                list_accounts_fn=accounts,
            ),
            core=self.core,
        )
        with self.assertRaises(AccountDiscoveryError) as ctx:
            run(server.list_accounts_at_broker())
        self.assertIn("account_ids", str(ctx.exception))
        self.assertIn("Test", str(ctx.exception))

    def test_multi_account_broker_returning_empty_raises(self):
        async def accounts():
            return []

        server = InProcessBroker(
            _spec(name="Test", multi_account=True, account_scoped_trade=True,
                  list_accounts_fn=accounts),
            core=self.core,
        )
        with self.assertRaises(AccountDiscoveryError):
            run(server.list_accounts_at_broker())

    def test_multi_account_broker_with_real_ids_passes_through(self):
        async def accounts():
            return ["A1", "A2", "A3"]

        server = InProcessBroker(
            _spec(name="Test", multi_account=True, account_scoped_trade=True,
                  list_accounts_fn=accounts),
            core=self.core,
        )
        self.assertEqual(run(server.list_accounts_at_broker()), ["A1", "A2", "A3"])


if __name__ == "__main__":
    unittest.main()
