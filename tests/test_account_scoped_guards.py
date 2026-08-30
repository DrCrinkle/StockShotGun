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
from execution.engine import ExecutionEngine, NullAccountStatusProvider  # noqa: E402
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


class _FakeBrokerServer:
    """Minimal `BrokerPort`-shaped fake — `_discover_accounts` only ever
    calls `list_accounts_at_broker` on it, so that's the only method that
    needs a real implementation."""

    def __init__(self, name: str, *, raises: BaseException | None = None,
                 accounts: list[str] | None = None):
        self.name = name
        self._raises = raises
        self._accounts = accounts or []

    async def list_accounts_at_broker(self) -> list[str]:
        if self._raises is not None:
            raise self._raises
        return self._accounts


class DiscoverAccountsPropagationTest(unittest.TestCase):
    """`ExecutionEngine._discover_accounts` (engine.py:1191) is `propose_order`'s
    only caller of `list_accounts_at_broker` — the one path the
    AccountDiscoveryError guard exists to protect. It gathers with
    `return_exceptions=True` and used to swallow every exception, including
    AccountDiscoveryError, dropping the misconfigured broker from the
    proposal with no trace. It must re-raise AccountDiscoveryError
    specifically while still tolerating ordinary per-broker failures."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = EnforcementCore(
            proposal_store=ProposalStore(tmp_path / "proposals.sqlite"),
            audit=AuditLog(tmp_path / "audit.jsonl"),
            breaker=CircuitBreaker(),
        )

    def _engine(self, servers: dict[str, _FakeBrokerServer]) -> ExecutionEngine:
        return ExecutionEngine(
            broker_servers=servers,  # type: ignore[arg-type]
            core=self.core,
            provider=NullAccountStatusProvider(),
        )

    def test_propagates_account_discovery_error(self):
        error = AccountDiscoveryError(
            "Test: spec sets multi_account=True but account discovery "
            "returned ['primary']."
        )
        servers = {
            "Good": _FakeBrokerServer("Good", accounts=["A1", "A2"]),
            "Test": _FakeBrokerServer("Test", raises=error),
        }
        engine = self._engine(servers)
        with self.assertRaises(AccountDiscoveryError) as ctx:
            run(engine._discover_accounts(["Good", "Test"]))
        self.assertIn("Test", str(ctx.exception))

    def test_tolerates_ordinary_exception_from_one_broker(self):
        servers = {
            "Flaky": _FakeBrokerServer("Flaky", raises=RuntimeError("network blip")),
            "Good": _FakeBrokerServer("Good", accounts=["A1", "A2"]),
        }
        engine = self._engine(servers)
        result = run(engine._discover_accounts(["Flaky", "Good"]))
        self.assertNotIn("Flaky", result)
        self.assertEqual(result["Good"], ["A1", "A2"])


from execution.engine import (  # noqa: E402
    AccountTargetError,
    filter_accounts_by_selection,
)


class ProposeOrderDoesNotReachThroughBrokerPortTest(unittest.TestCase):
    """`reject_untargetable_brokers`'s set of account-scoped broker names must
    come from `brokers.registry.get(name)`, a typed `Optional[BrokerSpec]`
    lookup — not `self.broker_servers[n].spec`. `broker_servers` is typed
    `dict[str, BrokerPort]` (execution/ports.py), and `BrokerPort` declares
    only the four async dispatch methods, no `.spec`. `SubprocessBrokerProxy`
    (agentic/_subprocess.py) genuinely has no `.spec` attribute, so a
    `.spec` reach-through would raise `AttributeError` under subprocess
    wiring instead of the intended `AccountTargetError` — silently breaking
    the BrokerPort in-process/subprocess interchangeability ADR 0003
    promises. `_FakeBrokerServer` below is deliberately `.spec`-less, the
    same shape a `SubprocessBrokerProxy` would present to this code path."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = EnforcementCore(
            proposal_store=ProposalStore(tmp_path / "proposals.sqlite"),
            audit=AuditLog(tmp_path / "audit.jsonl"),
            breaker=CircuitBreaker(),
        )

    def test_account_selection_on_a_spec_less_broker_raises_account_target_error(self):
        # "NotARealBroker" is absent from brokers.registry entirely, so
        # registry.get() returns None and the broker is correctly treated as
        # not account-scoped (blind) — exercising exactly the branch that
        # would have called `.spec` on the fake server had the old code
        # still been in place.
        servers = {
            "NotARealBroker": _FakeBrokerServer(
                "NotARealBroker", accounts=["A1", "A2"]
            ),
        }
        engine = ExecutionEngine(
            broker_servers=servers,  # type: ignore[arg-type]
            core=self.core,
            provider=NullAccountStatusProvider(),
        )
        with self.assertRaises(AccountTargetError) as ctx:
            run(
                engine.propose_order(
                    ticker="TSLA",
                    qty=1,
                    side="buy",
                    brokers=["NotARealBroker"],
                    accounts={"NotARealBroker": ["A1"]},
                )
            )
        self.assertIn("NotARealBroker", str(ctx.exception))


class FilterAccountsBySelectionTest(unittest.TestCase):
    DISCOVERED = {"SoFi": ["A1", "A2", "A3"], "Fennel": ["F1", "F2"]}

    def test_empty_selection_means_every_account(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {}), self.DISCOVERED
        )
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, None), self.DISCOVERED
        )

    def test_selection_narrows_one_broker_and_leaves_others_whole(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A2"]}),
            {"SoFi": ["A2"], "Fennel": ["F1", "F2"]},
        )

    def test_selection_preserves_discovery_order_not_argument_order(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A3", "A1"]}),
            {"SoFi": ["A1", "A3"], "Fennel": ["F1", "F2"]},
        )

    def test_unknown_account_is_rejected_with_the_valid_ids(self):
        with self.assertRaises(AccountTargetError) as ctx:
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["nope"]})
        message = str(ctx.exception)
        self.assertIn("nope", message)
        self.assertIn("A1", message)

    def test_unknown_broker_is_rejected(self):
        with self.assertRaises(AccountTargetError) as ctx:
            filter_accounts_by_selection(self.DISCOVERED, {"Schwab": ["S1"]})
        self.assertIn("Schwab", str(ctx.exception))

    def test_selecting_every_account_is_the_same_as_selecting_none(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A1", "A2", "A3"]}),
            self.DISCOVERED,
        )


from execution.engine import reject_untargetable_brokers  # noqa: E402


class RejectUntargetableBrokersTest(unittest.TestCase):
    SCOPED = {"Fennel"}

    def test_no_selection_is_allowed(self):
        self.assertIsNone(reject_untargetable_brokers(None, self.SCOPED))
        self.assertIsNone(reject_untargetable_brokers({}, self.SCOPED))

    def test_scoped_broker_is_allowed(self):
        self.assertIsNone(
            reject_untargetable_brokers({"Fennel": ["F1"]}, self.SCOPED)
        )

    def test_blind_broker_is_refused_by_name(self):
        with self.assertRaises(AccountTargetError) as ctx:
            reject_untargetable_brokers({"SoFi": ["A1"]}, self.SCOPED)
        message = str(ctx.exception)
        self.assertIn("SoFi", message)
        self.assertIn("--account", message)

    def test_message_lists_every_blind_broker_sorted(self):
        with self.assertRaises(AccountTargetError) as ctx:
            reject_untargetable_brokers(
                {"SoFi": ["A1"], "Chase": ["C1"], "Fennel": ["F1"]}, self.SCOPED
            )
        self.assertIn("Chase, SoFi", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
