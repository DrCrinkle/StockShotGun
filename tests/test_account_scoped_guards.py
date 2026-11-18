"""Guards that make the per-broker migration safe (ADR 0007).

`session_manager_accounts` returns the placeholder `["primary"]` whenever a
session has no `account_ids`. A broker whose flags flip before its session
populates real ids therefore produces one leg addressed to "primary", which the
dispatch guard rejects with a message that reads as a broker problem rather
than a migration problem. This fails it loudly at discovery instead.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from execution.in_process import (
    AccountDiscoveryError,
    ResolvedBroker,
    InProcessBroker,
)
from harness import fake_broker, make_core


async def _placeholder_trade(side, qty, ticker, price):
    raise NotImplementedError("not exercised by these tests")


async def _placeholder_holdings(ticker=None):
    raise NotImplementedError("not exercised by these tests")


def _spec(name: str = "Test", **overrides) -> ResolvedBroker:
    """A broker whose trade and holdings are never exercised; `overrides`
    sets the flags under test and `list_accounts_fn`."""
    return fake_broker(
        name,
        trade_fn=_placeholder_trade,
        holdings_fn=_placeholder_holdings,
        **overrides,
    )


class AccountDiscoveryGuardTest(unittest.TestCase):
    """`InProcessBroker(spec, core=...)` needs an EnforcementCore, but
    `list_accounts_at_broker` never touches it — a fresh temp-backed core per
    test just avoids each test defaulting to `EnforcementCore.from_default_paths()`
    (which would create `logs/proposals.sqlite` / `logs/audit.jsonl` relative
    to wherever pytest runs, same as every other InProcessBroker test avoids)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = make_core(tmp_path)

    def test_blind_broker_may_return_primary(self):
        async def accounts():
            return ["primary"]

        server = InProcessBroker(
            _spec(account_scoped=False, list_accounts_fn=accounts), core=self.core
        )
        self.assertEqual(asyncio.run(server.list_accounts_at_broker()), ["primary"])

    def test_account_scoped_broker_returning_only_primary_raises(self):
        async def accounts():
            return ["primary"]

        server = InProcessBroker(
            _spec(
                name="Test",
                account_scoped=True,
                list_accounts_fn=accounts,
            ),
            core=self.core,
        )
        with self.assertRaises(AccountDiscoveryError) as ctx:
            asyncio.run(server.list_accounts_at_broker())
        self.assertIn("account_ids", str(ctx.exception))
        self.assertIn("Test", str(ctx.exception))

    def test_account_scoped_broker_returning_empty_raises(self):
        async def accounts():
            return []

        server = InProcessBroker(
            _spec(name="Test", account_scoped=True,
                  list_accounts_fn=accounts),
            core=self.core,
        )
        with self.assertRaises(AccountDiscoveryError):
            asyncio.run(server.list_accounts_at_broker())

    def test_account_scoped_broker_with_real_ids_passes_through(self):
        async def accounts():
            return ["A1", "A2", "A3"]

        server = InProcessBroker(
            _spec(name="Test", account_scoped=True,
                  list_accounts_fn=accounts),
            core=self.core,
        )
        self.assertEqual(asyncio.run(server.list_accounts_at_broker()), ["A1", "A2", "A3"])


class _FakeBrokerServer:
    """Minimal `BrokerPort`-shaped fake: proposing an order only ever calls
    `list_accounts_at_broker` on it."""

    account_scoped = False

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
    """`ExecutionEngine._discover_accounts` is `propose_order`'s only caller of
    `list_accounts_at_broker` — the one path the AccountDiscoveryError guard
    exists to protect. It gathers with `return_exceptions=True` and originally
    swallowed every exception, including AccountDiscoveryError, dropping the
    misconfigured broker from the proposal with no trace.

    It must now SKIP that broker and SURFACE the skip (final review R22),
    rather than either swallowing it or re-raising. Re-raising aborted the
    whole fan-out: Fennel ships `account_scoped=True` and `get_fennel_session`
    swallows any auth failure into `sessions["fennel"] = None`, so one expired
    token would have taken a 14-broker order down mid-buy-window. Ordinary
    per-broker failures keep their pre-existing silent tolerance."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = make_core(tmp_path)

    def _engine(self, servers: dict[str, _FakeBrokerServer]) -> ExecutionEngine:
        return ExecutionEngine(
            broker_servers=servers,
            core=self.core,
            provider=PermissiveAccountStatusProvider(),
        )

    def test_skip_reaches_the_operator_in_propose_order(self):
        """The skip is worthless if it stops at `_discover_accounts`. It has to
        land in the dict `propose_order` returns, which is what the CLI renders
        and what the MCP router hands the agent."""
        servers = {
            "Good": _FakeBrokerServer("Good", accounts=["A1"]),
            "Test": _FakeBrokerServer(
                "Test", raises=AccountDiscoveryError("Test: no real account_ids")
            ),
        }
        engine = self._engine(servers)
        proposal = asyncio.run(
            engine.propose_order(
                ticker="TSLA", qty=1, side="buy", brokers=["Good", "Test"]
            )
        )
        discovery = [
            s
            for s in proposal["skipped_brokers"]
            if s["reason"] == "account_discovery_failed"
        ]
        self.assertEqual([s["broker"] for s in discovery], ["Test"])
        self.assertIn("no real account_ids", discovery[0]["detail"])
        # The survivor still fans out normally.
        self.assertEqual(proposal["accounts_by_broker"], {"Good": ["A1"]})

    def test_a_scoped_port_is_never_given_a_blind_leg_whatever_it_reports(self):
        """The engine holds the invariant itself, for any port: a scoped
        broker reporting only the blind placeholder (or nothing) sits the
        order out, and one reporting it beside real ids gets only the real
        ids. No such port can hand automate a leg with no account."""
        def scoped(name: str, accounts: list[str]) -> _FakeBrokerServer:
            server = _FakeBrokerServer(name, accounts=accounts)
            server.account_scoped = True
            return server

        engine = self._engine(
            {
                "Blind": scoped("Blind", ["primary"]),
                "Empty": scoped("Empty", []),
                "Mixed": scoped("Mixed", ["primary", "M1"]),
            }
        )
        accounts, skips = asyncio.run(engine._discover_accounts(["Blind", "Empty", "Mixed"]))
        self.assertEqual(accounts, {"Mixed": ["M1"]})
        self.assertEqual([broker for broker, _ in skips], ["Blind", "Empty"])
        self.assertIn("account-scoped", skips[0][1])

    def test_reports_an_ordinary_exception_from_one_broker_as_a_skip(self):
        """Any failure drops only that broker, and says so: a broker that
        vanished from an order without a word is the silent degradation the
        skip exists to prevent."""
        servers = {
            "Flaky": _FakeBrokerServer("Flaky", raises=RuntimeError("network blip")),
            "Good": _FakeBrokerServer("Good", accounts=["A1", "A2"]),
        }
        engine = self._engine(servers)
        proposal = asyncio.run(
            engine.propose_order(
                ticker="TSLA", qty=1, side="buy", brokers=["Flaky", "Good"]
            )
        )
        self.assertEqual(proposal["accounts_by_broker"], {"Good": ["A1", "A2"]})
        [skip] = [
            s for s in proposal["skipped_brokers"] if s["reason"] == "account_discovery_failed"
        ]
        self.assertEqual(skip["broker"], "Flaky")
        self.assertEqual(skip["detail"], "RuntimeError: network blip")


from execution.engine import (
    AccountTargetError,
    UnknownAccountError,
    filter_accounts_by_selection,
)


class ProposeOrderDoesNotReachThroughBrokerPortTest(unittest.TestCase):
    """`reject_untargetable_brokers`'s set of account-scoped broker names comes
    from `BrokerPort.account_scoped`, never `.broker`:
    `SubprocessBrokerProxy` has no `.broker`, so a reach-through would raise
    `AttributeError` under subprocess wiring instead of the intended
    `AccountTargetError`. `_FakeBrokerServer` below is deliberately
    `.broker`-less, the shape a `SubprocessBrokerProxy` presents."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = make_core(tmp_path)

    def test_account_selection_on_a_spec_less_broker_raises_account_target_error(self):
        servers = {
            "NotARealBroker": _FakeBrokerServer(
                "NotARealBroker", accounts=["A1", "A2"]
            ),
        }
        engine = ExecutionEngine(
            broker_servers=servers,
            core=self.core,
            provider=PermissiveAccountStatusProvider(),
        )
        with self.assertRaises(AccountTargetError) as ctx:
            asyncio.run(
                engine.propose_order(
                    ticker="TSLA",
                    qty=1,
                    side="buy",
                    brokers=["NotARealBroker"],
                    accounts={"NotARealBroker": ["A1"]},
                )
            )
        self.assertIn("NotARealBroker", str(ctx.exception))


class ProposeOrderReportsTheRealReasonTest(unittest.TestCase):
    """Final review I3 — each rejected `--account` must name its ACTUAL cause.

    `reject_untargetable_brokers` runs before `filter_accounts_by_selection`
    and built its blind-broker set from the order's broker names, so ANY name
    it did not recognise came back as "not supported yet ... migration
    pending" — which asserts the broker exists and is merely unmigrated. For a
    typo, or for a broker `--broker` excluded, that is a false explanation of
    a real rejection. Both cases are safe (they raise before a token is
    minted); only the reason was wrong.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.core = make_core(tmp_path)

    def _engine(self, servers):
        return ExecutionEngine(
            broker_servers=servers,
            core=self.core,
            provider=PermissiveAccountStatusProvider(),
        )

    def test_broker_outside_the_order_reports_unknown_not_migration_pending(self):
        engine = self._engine(
            {"Public": _FakeBrokerServer("Public", accounts=["primary"])}
        )
        with self.assertRaises(AccountTargetError) as ctx:
            asyncio.run(
                engine.propose_order(
                    ticker="KAPA",
                    qty=1,
                    side="buy",
                    brokers=["Public"],
                    accounts={"Typo": ["X"]},
                )
            )
        message = str(ctx.exception)
        self.assertIn("Typo", message)
        self.assertIn("not in this order's broker set", message)
        self.assertNotIn("migration", message)

    def test_blind_broker_in_the_order_still_reports_migration_pending(self):
        engine = self._engine(
            {"Public": _FakeBrokerServer("Public", accounts=["primary"])}
        )
        with self.assertRaises(AccountTargetError) as ctx:
            asyncio.run(
                engine.propose_order(
                    ticker="KAPA",
                    qty=1,
                    side="buy",
                    brokers=["Public"],
                    accounts={"Public": ["X"]},
                )
            )
        message = str(ctx.exception)
        self.assertIn("Public", message)
        self.assertIn("migration", message)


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
        """The ENGINE helper's contract: a broker the selection does not
        mention keeps ALL of its accounts.

        This is not the CLI's rule. `--account SoFi:A2` with no `--broker`
        must NOT leave Fennel at full fan-out — it must narrow the order to
        SoFi (`cli.trade.run_trade`, final review R23). The two live at
        different layers on purpose: by the time this helper runs, the caller
        has already decided the broker set, so "unmentioned" here means "the
        caller wants this broker whole", not "the operator forgot to name it".
        The implication belongs where `--broker` is resolved.
        """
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

    def test_unknown_accounts_are_named_per_broker_on_their_own_error(self):
        """An account discovery did not list is its own error, carrying every
        such account at every broker: a caller can tell "the broker no longer
        lists it" from every other refusal, and give up only those."""
        with self.assertRaises(UnknownAccountError) as ctx:
            filter_accounts_by_selection(
                self.DISCOVERED, {"SoFi": ["A1", "gone"], "Fennel": ["F9"]}
            )
        self.assertEqual(ctx.exception.unknown, {"SoFi": ["gone"], "Fennel": ["F9"]})
        self.assertIn("gone", str(ctx.exception))
        self.assertIn("F9", str(ctx.exception))

    def test_unknown_broker_is_rejected(self):
        with self.assertRaises(AccountTargetError) as ctx:
            filter_accounts_by_selection(self.DISCOVERED, {"Schwab": ["S1"]})
        self.assertNotIsInstance(ctx.exception, UnknownAccountError)
        self.assertIn("Schwab", str(ctx.exception))

    def test_selecting_every_account_is_the_same_as_selecting_none(self):
        self.assertEqual(
            filter_accounts_by_selection(self.DISCOVERED, {"SoFi": ["A1", "A2", "A3"]}),
            self.DISCOVERED,
        )


class ProposeOrderWithNoBrokerDiscoveredTest(unittest.TestCase):
    """Every broker sat out discovery: a gate refusal of its own, carrying
    each broker's reason, so the submission flow can drop the order and any
    other caller still reads it as a refusal."""

    def test_every_broker_failing_discovery_raises_no_broker_discovered(self):
        from enforcement import GateError
        from execution.engine import NoBrokerDiscovered

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = ExecutionEngine(
            broker_servers={
                "Flaky": _FakeBrokerServer("Flaky", raises=RuntimeError("network blip")),
                "Test": _FakeBrokerServer("Test", raises=AccountDiscoveryError("no ids")),
            },
            core=make_core(Path(tmp.name)),
            provider=PermissiveAccountStatusProvider(),
        )
        with self.assertRaises(NoBrokerDiscovered) as ctx:
            asyncio.run(
                engine.propose_order(ticker="TSLA", qty=1, side="buy", brokers=["Flaky", "Test"])
            )
        self.assertIsInstance(ctx.exception, GateError)
        self.assertEqual(ctx.exception.reason, "account_discovery_failed")
        self.assertEqual(
            ctx.exception.skips, [("Flaky", "RuntimeError: network blip"), ("Test", "no ids")]
        )


class ProposeOrderDropsTheSelectionOfASkippedBrokerTest(unittest.TestCase):
    """A broker that sat out account discovery is reported as a discovery
    skip, like any other; its `--account` selection does not turn that into a
    refusal of the whole order."""

    def test_a_selected_broker_that_failed_discovery_is_skipped_not_refused(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        flaky = _FakeBrokerServer("Flaky", raises=RuntimeError("network blip"))
        flaky.account_scoped = True
        engine = ExecutionEngine(
            broker_servers={"Flaky": flaky, "Good": _FakeBrokerServer("Good", accounts=["A1"])},
            core=make_core(Path(tmp.name)),
            provider=PermissiveAccountStatusProvider(),
        )
        proposal = asyncio.run(
            engine.propose_order(
                ticker="TSLA",
                qty=1,
                side="buy",
                brokers=["Flaky", "Good"],
                accounts={"Flaky": ["X1"]},
            )
        )
        self.assertEqual(proposal["accounts_by_broker"], {"Good": ["A1"]})
        self.assertEqual(
            [s["broker"] for s in proposal["skipped_brokers"]], ["Flaky"]
        )


from execution.engine import reject_untargetable_brokers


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

    def test_broker_outside_the_order_is_left_for_the_unknown_check(self):
        """Final review I3. A name absent from the order's broker set is not a
        blind broker — it is a typo, or a broker `--broker` excluded. Calling
        that "migration pending" is a false explanation, so this guard passes
        it through and `filter_accounts_by_selection` reports it as unknown."""
        self.assertIsNone(
            reject_untargetable_brokers(
                {"Typo": ["X"]}, self.SCOPED, known_brokers={"Fennel", "SoFi"}
            )
        )

    def test_blind_broker_inside_the_order_is_still_refused(self):
        with self.assertRaises(AccountTargetError) as ctx:
            reject_untargetable_brokers(
                {"SoFi": ["A1"]}, self.SCOPED, known_brokers={"Fennel", "SoFi"}
            )
        self.assertIn("SoFi", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
