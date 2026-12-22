"""Characterization ("golden") tests for the buy/sell CLI path, `cli.trade.run_trade`.

Pinned here:
  * the `--mock-brokers` result envelope (shape + exit code);
  * `--dry-run` as a full-pipeline rehearsal: propose and execute both run
    with `dry_run=True` (ADR 0006 Task 3);
  * multi-account fan-out rendering per LEG (ADR 0001);
  * execute-time rejection, pre-flight exhaustion, `--account` scoping and
    account-discovery skips.

The handler is driven in-process with a `Brokerage` holding the shared
`FakeEngine` and a session initializer that records what it was asked for.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from cli.common import Brokerage
from cli.trade import run_trade
from cli_runtime import CliRuntimeError, ExitCode
from engine_fake import FakeEngine
from execution.engine import AccountTargetError
from execution.ports import ExecutionResult
from harness import make_core


def _ctx(**over):
    base = dict(output_format="json", mock_brokers=False, dry_run=False)
    base.update(over)
    return SimpleNamespace(**base)


def _args(**over):
    base = dict(action="buy", quantity=1, ticker="XYZ", price=None, broker=None)
    base.update(over)
    return SimpleNamespace(**base)


def _brokerage(engine: FakeEngine, initialized: list | None = None) -> Brokerage:
    async def init_sessions(brokers):
        if initialized is not None:
            initialized.append(list(brokers))

    return Brokerage(engine=engine, init_sessions=init_sessions)


def _trade(args, context, engine: FakeEngine):
    return asyncio.run(run_trade(args, parser=None, context=context, brokerage=_brokerage(engine)))


# --------------------------------------------------------------------------
# Mock path — locks the _mock_batch_results envelope exactly.
# --------------------------------------------------------------------------
def test_mock_buy_envelope_is_pinned():
    args = _args(quantity=10, ticker="TSLA", broker=["Public", "Robinhood"])
    exit_code, data = asyncio.run(run_trade(args, parser=None, context=_ctx(mock_brokers=True)))

    # A mock run is the real order run against the mock engine, as a
    # rehearsal: the same envelope as a dry run, with `mock: True`.
    assert exit_code == ExitCode.SUCCESS
    assert {k: v for k, v in data.items() if k != "messages"} == {
        "mock": True,
        "dry_run": True,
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
                {
                    "ticker": "TSLA",
                    "action": "buy",
                    "successful": ["Public", "Robinhood"],
                    "failed": [],
                    "skipped": [],
                }
            ],
        },
        "validation_skipped": [],
        "discovery_skipped": [],
    }
    assert "✓ Public: mock: no broker called" in data["messages"]


def test_mock_sell_with_limit_price_is_pinned():
    args = _args(action="sell", quantity=5, ticker="AAPL", price=175.5, broker=["Public"])
    exit_code, data = asyncio.run(run_trade(args, parser=None, context=_ctx(mock_brokers=True)))

    assert exit_code == ExitCode.SUCCESS
    assert data["order"] == {
        "action": "sell",
        "quantity": 5,
        "ticker": "AAPL",
        "price": 175.5,
        "selected_brokers": ["Public"],
    }
    assert data["results"]["statuses"] == [
        {"ticker": "AAPL", "action": "sell", "successful": ["Public"], "failed": [], "skipped": []}
    ]


# --------------------------------------------------------------------------
# Live and dry-run envelopes.
# --------------------------------------------------------------------------
def test_live_buy_envelope_is_pinned():
    engine = FakeEngine()
    exit_code, data = _trade(
        _args(broker=["Public", "Robinhood"], split_ratio="1:10"), _ctx(), engine
    )

    assert exit_code == ExitCode.SUCCESS
    assert {k: v for k, v in data.items() if k != "messages"} == {
        "mock": False,
        "dry_run": False,
        "order": {
            "action": "buy",
            "quantity": 1,
            "ticker": "XYZ",
            "price": None,
            "selected_brokers": ["Public", "Robinhood"],
        },
        "results": {
            "successful": 2,
            "failed": 0,
            "skipped": 0,
            "statuses": [
                {
                    "ticker": "XYZ",
                    "action": "buy",
                    "successful": ["Public", "Robinhood"],
                    "failed": [],
                    "skipped": [],
                }
            ],
        },
        "validation_skipped": [],
        "discovery_skipped": [],
    }


def test_dry_run_is_full_pipeline_rehearsal():
    engine = FakeEngine()
    exit_code, data = _trade(_args(broker=["Public", "Robinhood"]), _ctx(dry_run=True), engine)

    proposes = engine.calls_to("propose_order")
    executes = engine.calls_to("execute_order")
    assert engine.call_order == ["validate_targets", "propose_order", "execute_order"]
    assert len(proposes) == 1 and proposes[0]["dry_run"] is True
    assert len(executes) == 1 and executes[0]["dry_run"] is True
    assert executes[0]["proposal_id"] == "p1"

    assert exit_code == ExitCode.SUCCESS
    assert data["dry_run"] is True
    assert data["results"]["successful"] == 2
    assert data["results"]["failed"] == 0
    assert any(
        "DRY RUN" in m and "rehearsal" in m.lower() for m in data.get("messages", [])
    )


def test_a_placed_buy_is_written_to_the_ledger_named_by_db_path(tmp_path):
    """`--db-path` used to be ignored by buy/sell: the ledger write went to the
    engine's default store. The run's store is the one written."""
    from rsa_domain.service import RsaService

    db = str(tmp_path / "run.sqlite3")
    engine = FakeEngine(holdings={"Public": {"acct-1": [{"symbol": "XYZ", "quantity": 1}]}})
    _, data = _trade(_args(broker=["Public"], split_ratio="1:10", db_path=db), _ctx(), engine)

    trade = RsaService(db).trade(1)
    assert trade is not None
    assert (trade.ticker, trade.split_ratio) == ("XYZ", "1:10")
    assert any("RSA ledger: trade #1" in m for m in data["messages"])


def test_a_lower_case_ticker_is_traded_upper_case():
    engine = FakeEngine()
    _, data = _trade(_args(ticker=" xyz ", broker=["Public"]), _ctx(), engine)

    assert engine.calls_to("propose_order")[0]["ticker"] == "XYZ"
    assert data["order"]["ticker"] == "XYZ"


def test_dry_run_banner_prints_once_in_text_mode(capsys):
    _trade(_args(broker=["Public"]), _ctx(dry_run=True, output_format="text"), FakeEngine())

    out = capsys.readouterr().out
    assert out.count("DRY RUN — full pipeline rehearsal, no orders placed") == 1
    assert "DRY RUN BUY 1 XYZ @ $market across 1 broker(s): Public" in out


def test_sessions_are_initialized_for_the_selected_brokers_before_any_engine_call():
    engine = FakeEngine()
    initialized: list = []

    async def init_sessions(brokers):
        initialized.append((list(brokers), list(engine.call_order)))

    brokerage = Brokerage(engine=engine, init_sessions=init_sessions)
    asyncio.run(run_trade(_args(broker=["Public", "Robinhood"]), None, _ctx(), brokerage))

    assert initialized == [(["Public", "Robinhood"], [])]


def test_account_scoped_fan_out_renders_per_leg():
    engine = FakeEngine(
        proposals=[
            {
                "proposal_id": "prop-multi",
                "estimated_usd": 3.0,
                "leg_count": 3,
                "accounts_by_broker": {"Robinhood": ["taxable", "ira"], "Public": ["primary"]},
                "skipped_brokers": [],
            }
        ]
    )
    exit_code, data = _trade(_args(ticker="TSLA", broker=["Public", "Robinhood"]), _ctx(), engine)

    assert exit_code == ExitCode.SUCCESS
    assert data["results"]["successful"] == 3
    assert data["results"]["failed"] == 0
    assert data["results"]["statuses"][0]["successful"] == [
        "Robinhood:taxable", "Robinhood:ira", "Public",
    ]


# --------------------------------------------------------------------------
# Execute-time rejection — must NOT read as success.
# --------------------------------------------------------------------------
def test_execute_rejection_is_not_success():
    engine = FakeEngine(
        executions=[
            ExecutionResult.rejected(
                "p1", False, "proposal_not_found", "no proposal with id p1"
            )
        ]
    )
    with pytest.raises(CliRuntimeError) as excinfo:
        _trade(_args(broker=["Public", "Robinhood"]), _ctx(), engine)

    assert excinfo.value.exit_code == ExitCode.FULL_BROKER_FAILURE


# --------------------------------------------------------------------------
# Pre-flight exhaustion: dry-run and live agree on the exit code.
# --------------------------------------------------------------------------
def test_dry_run_no_ready_brokers_matches_live_exit_code():
    outcomes = {}
    for dry_run in (False, True):
        engine = FakeEngine(preflight_failures={"Public": "nope"})
        exit_code, data = _trade(_args(broker=["Public"]), _ctx(dry_run=dry_run), engine)
        assert engine.calls_to("propose_order") == []
        assert data["results"]["successful"] == 0
        assert data["validation_skipped"] == [{"broker": "Public", "reason": "nope"}]
        outcomes[dry_run] = exit_code

    assert outcomes[True] == outcomes[False] == ExitCode.CONFIG_CREDENTIAL_MISSING


def test_a_broker_failing_preflight_is_dropped_before_propose_and_reported():
    engine = FakeEngine(preflight_failures={"Robinhood": "Insufficient shares (0 available)"})
    _, data = _trade(
        _args(action="sell", quantity=5, ticker="ABC", price=1.0, broker=["Public", "Robinhood"]),
        _ctx(),
        engine,
    )

    assert engine.calls_to("propose_order")[0]["brokers"] == ["Public"]
    assert engine.calls_to("execute_order")[0]["proposal_id"] == "p1"
    assert data["validation_skipped"] == [
        {"broker": "Robinhood", "reason": "Insufficient shares (0 available)"}
    ]
    assert data["results"]["skipped"] == 1
    assert "Robinhood" in data["results"]["statuses"][0]["skipped"]


# --------------------------------------------------------------------------
# --account (account-scoped-brokers plan, rulings R11 and R23).
# --------------------------------------------------------------------------
def test_account_target_error_is_invalid_args_not_internal_error():
    engine = FakeEngine(
        proposals=[
            AccountTargetError(
                "--account is not supported for Public yet: their trade "
                "functions place across every account at once."
            )
        ]
    )
    with pytest.raises(CliRuntimeError) as excinfo:
        _trade(_args(broker=["Public"], account=["Public:nope"]), _ctx(dry_run=True), engine)

    # The selector reached the engine; nothing was minted or executed.
    assert engine.calls_to("propose_order")[0]["accounts"] == {"Public": ["nope"]}
    assert engine.calls_to("execute_order") == []
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "Public" in str(excinfo.value)


def test_account_without_broker_targets_only_the_named_broker():
    engine = FakeEngine()
    _trade(_args(ticker="KAPA", account=["Fennel:acct0001"]), _ctx(dry_run=True), engine)

    propose = engine.calls_to("propose_order")
    assert len(propose) == 1
    assert propose[0]["brokers"] == ["Fennel"]
    assert propose[0]["accounts"] == {"Fennel": ["acct0001"]}


def test_an_account_at_a_broker_that_fails_preflight_does_not_refuse_the_order(tmp_path):
    """`--account Robinhood:R1` with Robinhood dropped at pre-flight: the
    selection goes with it, so Public is still bought and Robinhood is
    reported skipped (it was refused as INVALID_ARGS, nothing placed)."""
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import InProcessBroker
    from harness import fake_broker

    placed = []

    async def trade(side, qty, ticker, price, account_id=None):
        placed.append(account_id)
        return True

    async def holdings(ticker=None):
        return {}

    async def accounts():
        return ["R1", "R2"]

    async def refuses(action, quantity, ticker, price):
        return False, "quote unavailable"

    core = make_core(tmp_path)
    robinhood = fake_broker(
        "Robinhood",
        trade_fn=trade,
        holdings_fn=holdings,
        list_accounts_fn=accounts,
        account_scoped=True,
    )
    public = fake_broker("Public", trade_fn=trade, holdings_fn=holdings)
    engine = ExecutionEngine(
        broker_servers={b.spec.name: InProcessBroker(b, core=core) for b in (robinhood, public)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        validators={"Robinhood": refuses},
    )

    async def init_sessions(brokers):
        return None

    code, data = asyncio.run(
        run_trade(
            _args(ticker="KAPA", price=1, broker=["Robinhood","Public"], account=["Robinhood:R1"]),
            None,
            _ctx(),
            Brokerage(engine=engine, init_sessions=init_sessions),
        )
    )

    assert code == ExitCode.SUCCESS
    assert placed == [None]
    assert data["validation_skipped"] == [{"broker": "Robinhood", "reason": "quote unavailable"}]


def test_the_flow_still_refuses_a_selection_naming_a_broker_outside_the_order(tmp_path):
    """Only a broker dropped at pre-flight loses its selection. One the order
    never had is a mistake, refused before anything is minted, and not as an
    account the broker stopped listing."""
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider, UnknownAccountError
    from execution.in_process import InProcessBroker
    from harness import fake_broker
    from orders.submission import Order, OrderRefused, propose_orders

    async def trade(side, qty, ticker, price):
        raise AssertionError("nothing may be placed")

    async def holdings(ticker=None):
        return {}

    async def init_sessions(brokers):
        return None

    core = make_core(tmp_path)
    public = fake_broker("Public", trade_fn=trade, holdings_fn=holdings)
    engine = ExecutionEngine(
        broker_servers={"Public": InProcessBroker(public, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    order = Order(
        action="buy", quantity=1, ticker="KAPA", price=None, brokers=("Public",),
        accounts={"Robinhood": ["R1"]},
    )
    with pytest.raises(OrderRefused) as refused:
        asyncio.run(
            propose_orders(
                [order], engine=engine, init_sessions=init_sessions, dry_run=True,
                emit=lambda line: None,
            )
        )

    assert isinstance(refused.value.cause, AccountTargetError)
    assert not isinstance(refused.value.cause, UnknownAccountError)
    assert "not in this order's broker set" in str(refused.value.cause)


def test_account_naming_a_broker_outside_broker_flag_is_rejected():
    """Both flags given and disagreeing is an error, not a silent union or drop."""
    engine = FakeEngine()
    with pytest.raises(CliRuntimeError) as excinfo:
        _trade(
            _args(ticker="KAPA", broker=["Public"], account=["Fennel:acct0001"]),
            _ctx(dry_run=True),
            engine,
        )

    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert "Fennel" in str(excinfo.value)
    assert engine.calls == []


# --------------------------------------------------------------------------
# Account-discovery skips (final review R22): the operator has to SEE them.
# --------------------------------------------------------------------------
def test_discovery_skip_is_surfaced_in_the_envelope():
    engine = FakeEngine(
        proposals=[
            {
                "proposal_id": "prop-skip",
                "estimated_usd": 1.0,
                "leg_count": 1,
                "accounts_by_broker": {"Public": ["primary"]},
                "skipped_brokers": [
                    {
                        "broker": "Robinhood",
                        "account_id": "",
                        "reason": "account_discovery_failed",
                        "detail": "Robinhood: spec is account_scoped but ...",
                    }
                ],
            }
        ]
    )
    _, data = _trade(_args(ticker="KAPA", broker=["Public", "Robinhood"]), _ctx(), engine)

    assert data["results"]["successful"] == 1
    assert data["discovery_skipped"] == [
        {"broker": "Robinhood", "reason": "Robinhood: spec is account_scoped but ..."}
    ]
    assert data["results"]["skipped"] == 1
    assert "Robinhood" in data["results"]["statuses"][0]["skipped"]


def test_every_broker_skipped_at_discovery_is_not_success(tmp_path):
    """An order that placed nothing anywhere must never exit 0. With every
    broker dropped at account discovery nothing is proposed, the same as
    every broker failing pre-flight: exit 3, with each broker's reason."""
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import AccountDiscoveryError

    class _NoAccounts:
        account_scoped = False

        async def list_accounts_at_broker(self):
            raise AccountDiscoveryError("session yielded no real account_ids")

    engine = ExecutionEngine(
        broker_servers={"Public": _NoAccounts(), "Robinhood": _NoAccounts()},
        core=make_core(tmp_path),
        provider=PermissiveAccountStatusProvider(),
    )

    async def init_sessions(brokers):
        return None

    exit_code, data = asyncio.run(
        run_trade(
            _args(ticker="KAPA", broker=["Public", "Robinhood"]),
            None,
            _ctx(),
            Brokerage(engine=engine, init_sessions=init_sessions),
        )
    )

    assert exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert data["results"]["successful"] == 0
    assert data["discovery_skipped"] == [
        {"broker": "Public", "reason": "session yielded no real account_ids"},
        {"broker": "Robinhood", "reason": "session yielded no real account_ids"},
    ]


def test_a_sell_whose_only_broker_fails_discovery_exits_non_zero_with_the_reason(tmp_path):
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import InProcessBroker
    from harness import fake_broker

    async def trade(side, qty, ticker, price, account_id=None):
        raise AssertionError("nothing may be placed")

    async def holdings(ticker=None):
        return {}

    async def accounts():
        raise RuntimeError("token refresh in flight")

    core = make_core(tmp_path)
    robinhood = fake_broker(
        "Robinhood",
        trade_fn=trade,
        holdings_fn=holdings,
        list_accounts_fn=accounts,
        account_scoped=True,
    )
    engine = ExecutionEngine(
        broker_servers={"Robinhood": InProcessBroker(robinhood, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )

    async def init_sessions(brokers):
        return None

    exit_code, data = asyncio.run(
        run_trade(
            _args(action="sell", ticker="KAPA", broker=["Robinhood"]),
            None,
            _ctx(),
            Brokerage(engine=engine, init_sessions=init_sessions),
        )
    )

    assert exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert data["discovery_skipped"] == [
        {"broker": "Robinhood", "reason": "RuntimeError: token refresh in flight"}
    ]
    assert any("[discovery]" in line and "token refresh" in line for line in data["messages"])


# --------------------------------------------------------------------------
# A broker whose module failed to load (real engine, fake brokers).
# --------------------------------------------------------------------------
_UNLOADABLE = "ModuleNotFoundError: No module named 'public_sdk'"


def _estate_with_unloadable(tmp_path, unloadable, placed, *, scoped=()):
    """A real engine, built as `from_all_brokers` builds one, over every
    enabled broker: a fake for each (account-scoped with accounts A1 and A2
    when named in `scoped`) except `unloadable`, which failed to load.
    Every placement is appended to `placed` as (broker, account)."""
    from brokers import registry
    from execution.engine import ExecutionEngine
    from execution.in_process import BrokerUnavailable
    from harness import fake_broker

    def broker(name):
        async def trade(side, qty, ticker, price, account_id=None):
            placed.append((name, account_id))
            return True

        async def holdings(ticker=None):
            return {}

        async def accounts():
            return ["A1", "A2"]

        if name in scoped:
            return fake_broker(
                name, trade_fn=trade, holdings_fn=holdings, list_accounts_fn=accounts,
                account_scoped=True,
            )
        return fake_broker(name, trade_fn=trade, holdings_fn=holdings)

    loaded = {
        name: BrokerUnavailable(name, _UNLOADABLE) if name == unloadable else broker(name)
        for name in registry.enabled_names()
    }
    from execution.engine import PermissiveAccountStatusProvider
    return ExecutionEngine.from_brokers(loaded, core=make_core(tmp_path), provider=PermissiveAccountStatusProvider())


async def _no_sessions(brokers):
    return None


def test_a_default_buy_places_everywhere_but_a_broker_that_failed_to_load(tmp_path):
    """With no `--broker` the order goes to every enabled broker. One whose
    module failed to load was missing from the engine, so propose refused the
    whole order as an unknown broker and nothing placed anywhere. It is now
    skipped, with its load failure, and the rest place."""
    from brokers import registry

    placed: list = []
    engine = _estate_with_unloadable(tmp_path, "Public", placed)
    code, data = asyncio.run(
        run_trade(_args(ticker="KAPA", price=1), None, _ctx(), Brokerage(engine=engine, init_sessions=_no_sessions))
    )

    others = [name for name in registry.enabled_names() if name != "Public"]
    assert code == ExitCode.SUCCESS
    assert sorted(broker for broker, _ in placed) == sorted(others)
    assert data["discovery_skipped"] == [
        {
            "broker": "Public",
            "reason": f"Public is unavailable: its broker module could not be loaded ({_UNLOADABLE})",
        }
    ]
    assert data["results"]["successful"] == len(others)
    assert data["results"]["skipped"] == 1
    assert any(
        line.startswith("[discovery] ⚠ Public skipped") and _UNLOADABLE in line
        for line in data["messages"]
    )


def test_an_account_selection_at_a_broker_that_failed_to_load_is_skipped_not_refused(tmp_path):
    """An unavailable broker keeps its spec's scoping, so `--account` at it
    is not refused as account-blind; the broker sits the order out with its
    selection and the order goes on at the others."""
    placed: list = []
    engine = _estate_with_unloadable(tmp_path, "Robinhood", placed, scoped=("Fennel",))
    code, data = asyncio.run(
        run_trade(
            _args(ticker="KAPA", price=1, broker=["Robinhood","Fennel"], account=["Robinhood:R1", "Fennel:A2"]),
            None,
            _ctx(),
            Brokerage(engine=engine, init_sessions=_no_sessions),
        )
    )

    assert code == ExitCode.SUCCESS
    assert placed == [("Fennel", "A2")]
    assert [s["broker"] for s in data["discovery_skipped"]] == ["Robinhood"]


def test_a_broker_the_registry_does_not_know_is_still_refused(tmp_path):
    """Only an enabled broker is held unavailable. A name outside the
    registry is a mistake, refused at propose before anything is minted."""
    from enforcement import GateError
    from execution.engine import UnknownBroker

    placed: list = []
    engine = _estate_with_unloadable(tmp_path, "Public", placed)
    with pytest.raises(GateError, match=r"unknown broker\(s\): \['Nope'\]"):
        asyncio.run(
            engine.propose_order(ticker="KAPA", qty=1, side="buy", brokers=["Nope"], dry_run=True)
        )
    with pytest.raises(UnknownBroker):
        asyncio.run(engine.read_holdings("Nope", "KAPA"))
    assert placed == []
