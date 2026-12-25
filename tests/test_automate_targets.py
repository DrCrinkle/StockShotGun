"""What `automate` owes each source across runs.

A source (a due buy signal, a pending sell trigger) is sent to its targets: a
broker, or one account at an account-scoped broker. A target that placed is
never sent that source's order again; a target the run could not reach stays
owed and is the only one the next run sends to; the source is executed once
nothing it needs is still owed. Each test runs `automate` more than once over
one store, as consecutive processes would.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from cli.automate import run_automate
from cli.common import Brokerage, _no_sessions
from cli_runtime import CliRuntimeError, ExitCode
from engine_fake import FakeEngine
from execution.ports import ExecutionResult, PlaceResult
from harness import engine_over, pre_round5_store, rows, seed_buys, seed_sell, statuses
from rsa_domain.recap import AutomationRecapStore
from rsa_domain.service import RsaService


def _configured(*names):
    async def configured(brokers):
        return {b for b in brokers if b in names}

    return configured


def _run(tmp_path, db, engine, *, broker=None, recap="no signals here", configured=None, **ctx):
    recap_file = tmp_path / "recap.txt"
    recap_file.write_text(recap, encoding="utf-8")
    args = SimpleNamespace(
        recap_file=str(recap_file),
        db_path=db,
        today_mmdd=None,
        default_qty=1,
        order_limit=['buy:TSLA=1', 'buy:KAPA=1', 'sell:KAPA=1'],
        broker=list(broker) if broker else None,
    )
    context = SimpleNamespace(
        **{"output_format": "json", "mock_brokers": False, "dry_run": False, **ctx}
    )
    kwargs = {} if configured is None else {"configured": configured}
    brokerage = Brokerage(engine=engine, init_sessions=_no_sessions, **kwargs)
    return asyncio.run(run_automate(args, parser=None, context=context, brokerage=brokerage))


def _proposed(engine):
    return [(p["side"], p["qty"], p["brokers"], p["accounts"]) for p in engine.calls_to("propose_order")]


def _holds(qty_by_broker):
    return {
        broker: (
            qty
            if isinstance(qty, (dict, Exception))
            else {"a1": [{"symbol": "KAPA", "quantity": qty}]}
        )
        for broker, qty in qty_by_broker.items()
    }


def _execution(pid, side, legs, ticker="TSLA"):
    return ExecutionResult(
        proposal_id=pid,
        dry_run=False,
        ticker=ticker,
        side=side,
        qty=1,
        legs=tuple(
            PlaceResult(
                broker=broker,
                account_id=account,
                ok=ok,
                dry_run=False,
                idempotency_key=f"k-{pid}-{account}",
                reason=None if ok else "broker_reported_failure",
            )
            for broker, account, ok in legs
        ),
    )




@pytest.mark.parametrize('phase', ['validate_targets', 'execute_order'])
def test_overlap_dispatches_once(tmp_path, phase, monkeypatch):
    """Start another invocation while the first holds either a stale plan or a live attempt."""
    db = str(tmp_path / 's.db')
    seed_buys(db, "TSLA")
    first, second = FakeEngine(), FakeEngine()
    original = getattr(first, phase)

    async def interleave(**kw):
        args = SimpleNamespace(recap_file=str(tmp_path / 'recap.txt'), db_path=db,
                               today_mmdd=None, default_qty=1, broker=['Public'])
        context = SimpleNamespace(output_format='json', mock_brokers=False, dry_run=False)
        await run_automate(args, None, context, Brokerage(second, _no_sessions))
        return await original(**kw)

    monkeypatch.setattr(first, phase, interleave)
    code, data = _run(tmp_path, db, first, broker=('Public',))
    if phase == 'validate_targets':  # the other run placed it before this one could
        assert code == ExitCode.FULL_BROKER_FAILURE
        assert data['unsent'] == [
            {'kind': 'buy', 'id': 1, 'ticker': 'TSLA', 'quantity': 1, 'brokers': ['Public']}
        ]
        assert any('another run' in m for m in data['messages'])
        assert not any('reconcile' in m for m in data['messages'])
    else:
        assert code == ExitCode.SUCCESS and 'unsent' not in data
    assert sum(len(e.calls_to('execute_order')) for e in (first, second)) == 1
    assert statuses(db, 'buy_signals') == {1: 'executed'}


@pytest.mark.parametrize('reason', ['broker_sdk_failure', 'exception', 'interrupted'])
def test_ambiguous_buy_is_held_across_runs(tmp_path, reason):
    db = str(tmp_path / 's.db')
    seed_buys(db, "TSLA")
    if reason == 'interrupted':
        with pytest.raises(RuntimeError, match='lost reply'):
            _run(tmp_path, db, FakeEngine(executions=[RuntimeError('lost reply')]), broker=('Public',))
    else:
        leg = PlaceResult('Public', 'primary', False, False, 'k', reason=reason)
        result = ExecutionResult('p1', False, 'TSLA', 'buy', 1, (leg,))
        _run(tmp_path, db, FakeEngine(executions=[result]), broker=('Public',))
    retry = FakeEngine()
    code, data = _run(tmp_path, db, retry, broker=('Public',))
    assert not retry.calls_to('execute_order')
    assert code == ExitCode.FULL_BROKER_FAILURE
    assert data['held'][0]['brokers'] == ['Public']
    assert any('reconcil' in m.lower() for m in data['messages'])


def test_completed_subset_cannot_close_over_another_runs_new_debt(tmp_path, monkeypatch):
    db = str(tmp_path / 's.db')
    seed_buys(db, "TSLA")
    engine = FakeEngine()
    dispatch = engine.execute_order

    async def concurrent_selection(**kwargs):
        RsaService(db).need_brokers('buy', 1, ['Tradier'], datetime.now())
        return await dispatch(**kwargs)

    monkeypatch.setattr(engine, 'execute_order', concurrent_selection)
    _, result = _run(tmp_path, db, engine, broker=('Public',))
    assert result['executed_buy_signals'] == []
    assert result['still_owed'][0]['brokers'] == ['Tradier']
    assert statuses(db, 'buy_signals') == {1: 'pending'}


def test_adapter_that_swallows_a_timeout_is_not_retried(tmp_path, monkeypatch, broker_sessions):
    from brokers import fennel, registry
    from execution.in_process import resolve_broker

    db = str(tmp_path / 's.db')
    seed_buys(db, "TSLA")
    broker_sessions['Fennel'] = {'access_token': 'test', 'account_ids': ['A']}
    requests = []

    async def lost_reply(url, **kwargs):
        requests.append(kwargs['json']['account_id'])
        raise TimeoutError('reply lost after submit')

    monkeypatch.setattr(fennel.http_client, 'post', lost_reply)
    spec = registry.get('Fennel')
    assert spec is not None
    for index in range(2):
        engine = engine_over(tmp_path / str(index), resolve_broker(spec))
        _, data = _run(tmp_path, db, engine, broker=('Fennel',))
        assert requests == ['A']
        assert data['held'][0]['brokers'] == ['Fennel']


@pytest.mark.parametrize('placed', [True, False])
def test_known_result_follows_supersession_during_dispatch(tmp_path, monkeypatch, placed):
    db = str(tmp_path / 's.db')
    engine = FakeEngine(holdings=_holds({'Tradier': 2}))

    async def finish(**kwargs):
        for suffix in ('updated', 'reconfirmed'):
            RsaService(db).ingest_recap(STOCK_BACK.format('Tradier ' + suffix), datetime.now())
        return _execution(kwargs['proposal_id'], 'sell', [('Tradier', 'primary', placed)], 'KAPA')

    monkeypatch.setattr(engine, 'execute_order', finish)
    _run(tmp_path, db, engine, recap=STOCK_BACK.format('Tradier'))
    followup = FakeEngine(holdings=_holds({'Tradier': 2}))
    _, data = _run(tmp_path, db, followup)
    assert not data.get('held')
    assert len(followup.calls_to('execute_order')) == int(not placed)
    assert statuses(db, 'pending_sell_triggers') == {1: 'superseded', 2: 'superseded', 3: 'executed'}


def test_lazy_login_failure_never_reaches_dispatch_and_can_retry(tmp_path):
    from brokers.browser_utils import BrowserBrokerClient
    from harness import fake_broker

    attempts = []
    class Client(BrowserBrokerClient):
        async def _authenticate(self):
            attempts.append('login')
            if len(attempts) == 1:
                raise RuntimeError('login unavailable')

        async def _trade_impl(self, side, qty, ticker, price):
            attempts.append('sent')
            return True

    async def positions(ticker):
        return {}

    db = str(tmp_path / 's.db')
    seed_buys(db, "TSLA")
    client = Client('test', 'test')
    broker = fake_broker('Chase', trade_fn=client.trade, holdings_fn=positions)
    for _ in range(2):
        _run(tmp_path, db, engine_over(tmp_path, broker), broker=('Chase',))
    assert attempts == ['login', 'login', 'sent']


def test_supersession_preserves_pending_reconciliation(tmp_path):
    db = str(tmp_path / 's.db')
    first = FakeEngine(holdings=_holds({'Tradier': 2}), executions=[RuntimeError('lost reply')])
    with pytest.raises(RuntimeError):
        _run(tmp_path, db, first, recap=STOCK_BACK.format('Tradier'))
    second = FakeEngine(holdings=_holds({'Tradier': 2}))
    _, data = _run(tmp_path, db, second, recap=STOCK_BACK.format('Tradier updated'))
    store = AutomationRecapStore(db)
    store.mark_sell_triggers_executed([1], datetime.now())
    store.close()
    assert statuses(db, 'pending_sell_triggers') == {1: 'superseded', 2: 'pending'}
    assert not second.calls_to('execute_order')
    assert data['held'][0]['id'] == 2


def test_a_buy_a_broker_sat_out_is_retried_only_at_that_broker(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")

    first = FakeEngine(preflight_failures={"Tradier": "symbol not tradable"})
    _, data = _run(tmp_path, db, first, broker=("Public", "Tradier"))
    assert _proposed(first) == [("buy", 1, ["Public"], None)]
    assert data["executed_buy_signals"] == []
    assert statuses(db, "buy_signals") == {1: "pending"}

    second = FakeEngine()
    _, data = _run(tmp_path, db, second, broker=("Public", "Tradier"))
    assert _proposed(second) == [("buy", 1, ["Tradier"], None)]
    assert data["executed_buy_signals"] == [1]
    assert statuses(db, "buy_signals") == {1: "executed"}


def test_a_narrower_broker_selection_neither_resends_nor_closes(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    _run(tmp_path, db, FakeEngine(preflight_failures={"Tradier": "halted"}), broker=("Public", "Tradier"))

    narrower = FakeEngine()
    _, data = _run(tmp_path, db, narrower, broker=("Public",))

    assert narrower.calls_to("propose_order") == []
    assert statuses(db, "buy_signals") == {1: "pending"}
    assert any("Tradier" in line and "TSLA" in line for line in data["messages"])


def test_a_cash_skip_is_not_closed_by_a_sibling_placement(tmp_path):
    db = str(tmp_path / 's.db')
    seed_buys(db, "TSLA")
    proposal = {'proposal_id': 'p1', 'accounts_by_broker': {'TastyTrade': ['A']},
                'skipped_brokers': [{'broker': 'TastyTrade', 'account_id': 'B',
                                     'reason': 'insufficient_settled_cash:1<10'}]}
    first = FakeEngine(proposals=[proposal])
    _, data = _run(tmp_path, db, first, broker=('TastyTrade',))
    assert not data['executed_buy_signals']
    assert any('insufficient_settled_cash' in line for line in data['messages'])
    second = FakeEngine()
    _run(tmp_path, db, second, broker=('TastyTrade',))
    assert _proposed(second) == [('buy', 1, ['TastyTrade'], {'TastyTrade': ['B']})]


def test_a_buy_at_a_scoped_broker_is_retried_only_in_the_account_that_failed(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    first = FakeEngine(
        executions=[_execution("p1", "buy", [("Robinhood", "R1", True), ("Robinhood", "R2", False)])]
    )
    _run(tmp_path, db, first, broker=("Robinhood",))
    assert statuses(db, "buy_signals") == {1: "pending"}

    second = FakeEngine()
    _, data = _run(tmp_path, db, second, broker=("Robinhood",))
    assert _proposed(second) == [("buy", 1, ["Robinhood"], {"Robinhood": ["R2"]})]
    assert data["executed_buy_signals"] == [1]


def test_a_recap_that_edits_only_a_buy_lines_notes_buys_once(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    first = FakeEngine()
    _run(tmp_path, db, first, broker=("Public",), recap="-UPCOMING BUYS-\nKAPA - 1:10 - round 1\n")
    second = FakeEngine()
    _, data = _run(
        tmp_path,
        db,
        second,
        broker=("Public",),
        recap="-UPCOMING BUYS-\nKAPA - 1:10 - round 1 - confirmed in 8-K\n",
    )

    assert _proposed(first) == [("buy", 1, ["Public"], None)]
    assert _proposed(second) == []
    assert data["ingestion"]["new_buy_signals"] == 0
    assert statuses(db, "buy_signals") == {1: "executed"}


def _broker_states(db, kind):
    return {
        r["broker"]: r["state"]
        for r in rows(
            db,
            "SELECT broker, state FROM automation_targets"
            " WHERE kind = ? AND account_id = '' ORDER BY broker",
            kind,
        )
    }


def test_a_placed_leg_naming_no_account_at_a_scoped_broker_is_recorded_not_raised(tmp_path):
    """Recording runs after the order placed, so it never raises. A leg with
    no account at a scoped broker (no engine sends one) is read at the
    broker's level: placed, so the broker is done and the buy executed once.
    A raise here would record nothing, and every later run would buy again."""
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    engine = FakeEngine(executions=[_execution("p1", "buy", [("Robinhood", "primary", True)])])
    _, data = _run(tmp_path, db, engine, broker=("Robinhood",))

    assert data["executed_buy_signals"] == [1]
    assert statuses(db, "buy_signals") == {1: "executed"}
    assert _broker_states(db, "buy") == {"Robinhood": "done"}
    assert _account_states(db, "buy") == {}


def test_a_failed_leg_naming_no_account_at_a_scoped_broker_stays_owed(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    engine = FakeEngine(executions=[_execution("p1", "buy", [("Robinhood", "primary", False)])])
    _, data = _run(tmp_path, db, engine, broker=("Robinhood",))

    assert statuses(db, "buy_signals") == {1: "pending"}
    assert _broker_states(db, "buy") == {"Robinhood": "owed"}
    assert data["still_owed"] == [
        {"kind": "buy", "id": 1, "ticker": "TSLA", "brokers": ["Robinhood"]}
    ]


def test_automate_reads_scoping_from_the_engine_that_made_the_legs(tmp_path):
    """This engine runs a broker named Robinhood account-blind though the
    registry says scoped. It sends one blind leg; automate reads the legs the
    engine's way, records the broker done, and the next run places nothing."""
    from harness import fake_broker

    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    placed: list[str | None] = []

    async def trade(side, qty, ticker, price, account_id=None):
        placed.append(account_id)
        return True

    async def holdings(ticker=None):
        return {}

    blind = fake_broker("Robinhood", trade_fn=trade, holdings_fn=holdings)
    for run in (1, 2):
        engine = engine_over(tmp_path / f"e{run}", blind)
        _run(tmp_path, db, engine, broker=("Robinhood",))

    assert placed == [None]
    assert statuses(db, "buy_signals") == {1: "executed"}
    assert _broker_states(db, "buy") == {"Robinhood": "done"}


def test_a_scoped_broker_discovering_only_the_blind_placeholder_places_nothing(tmp_path):
    """A scoped broker whose discovery yields only the blind placeholder sits
    the order out (discovery skip), so no leg is sent, nothing raises, and the
    buy stays owed there."""
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    for run in (1, 2):
        engine, placed = _real_estate(tmp_path / f"e{run}", ["primary"])
        _, data = _run(tmp_path, db, engine, broker=("Robinhood",))
        assert placed == []
        assert [s["broker"] for s in data["discovery_skipped"]] == ["Robinhood"]

    assert statuses(db, "buy_signals") == {1: "pending"}
    assert _broker_states(db, "buy") == {"Robinhood": "owed"}


def _real_estate(
    tmp_path,
    accounts,
    trade_ok=lambda account: True,
    *,
    public=None,
    preflight_fails=(),
    discovery_fails=False,
    holdings=None,
):
    """A real ExecutionEngine over an account-scoped Robinhood listing
    `accounts` and, when `public` is given, an account-blind Public whose
    trade returns it. `trade_ok(account)` is Robinhood's per-account outcome;
    a broker in `preflight_fails` refuses its pre-flight check; with
    `discovery_fails` Robinhood's account list raises. `holdings` maps a
    broker to what its holdings read returns. Returns the engine and the
    (broker, account) of every order placed, Public's as (Public, None)."""
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import InProcessBroker
    from harness import fake_broker, make_core

    placed: list[tuple[str, str | None]] = []
    held = holdings or {}

    async def rh_trade(side, qty, ticker, price, account_id=None):
        if trade_ok(account_id):
            placed.append(("Robinhood", account_id))
            return True
        return False

    async def rh_holdings(ticker=None):
        return held.get("Robinhood", {})

    async def rh_accounts():
        if discovery_fails:
            raise RuntimeError("token refresh in flight")
        return list(accounts)

    async def public_trade(side, qty, ticker, price):
        if public:
            placed.append(("Public", None))
        return bool(public)

    async def public_holdings(ticker=None):
        return held.get("Public", {})

    async def refuses(action, quantity, ticker, price):
        return False, "quote unavailable"

    core = make_core(tmp_path)
    brokers = [
        fake_broker(
            "Robinhood",
            trade_fn=rh_trade,
            holdings_fn=rh_holdings,
            list_accounts_fn=rh_accounts,
            account_scoped=True,
        )
    ]
    if public is not None:
        brokers.append(fake_broker("Public", trade_fn=public_trade, holdings_fn=public_holdings))
    engine = ExecutionEngine(
        broker_servers={b.spec.name: InProcessBroker(b, core=core) for b in brokers},
        core=core,
        provider=PermissiveAccountStatusProvider(),
        validators={name: refuses for name in preflight_fails},
    )
    return engine, placed


def _account_states(db, kind):
    return {
        r["account_id"]: r["state"]
        for r in rows(
            db,
            "SELECT account_id, state FROM automation_targets"
            " WHERE kind = ? AND account_id != '' ORDER BY account_id",
            kind,
        )
    }


def test_an_owed_account_the_broker_no_longer_lists_is_released_not_retried_forever(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    first, placed = _real_estate(tmp_path / "e1", ["R1", "R2"], lambda a: a == "R1")
    _run(tmp_path, db, first, broker=("Robinhood",))
    assert placed == [("Robinhood", "R1")]

    # R2 is gone: naming it is refused before anything executes.
    second, placed = _real_estate(tmp_path / "e2", ["R1"])
    with pytest.raises(CliRuntimeError) as refused:
        _run(tmp_path, db, second, broker=("Robinhood",))
    assert refused.value.exit_code == ExitCode.INVALID_ARGS
    assert placed == []

    # The next run neither wedges on R2 nor buys again in R1.
    third, placed = _real_estate(tmp_path / "e3", ["R1"])
    _, data = _run(tmp_path, db, third, broker=("Robinhood",))
    assert placed == []
    assert data["executed_buy_signals"] == [1]


def test_only_the_accounts_the_broker_no_longer_lists_are_released(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    first, _ = _real_estate(tmp_path / "e1", ["R1", "R2", "R3"], lambda a: a == "R1")
    _run(tmp_path, db, first, broker=("Robinhood",))

    second, placed = _real_estate(tmp_path / "e2", ["R1", "R3"])
    with pytest.raises(CliRuntimeError):
        _run(tmp_path, db, second, broker=("Robinhood",))
    assert placed == []
    assert _account_states(db, "buy") == {"R1": "placed", "R2": "released", "R3": "failed"}

    # R3 is still listed and still owed: the next run buys it there and only there.
    third, placed = _real_estate(tmp_path / "e3", ["R1", "R3"])
    _, data = _run(tmp_path, db, third, broker=("Robinhood",))
    assert placed == [("Robinhood", "R3")]
    assert data["executed_buy_signals"] == [1]


def test_a_scoped_broker_failing_preflight_on_a_retry_stays_owed_in_its_failed_account(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    both = ("Robinhood", "Public")
    first, placed = _real_estate(tmp_path / "e1", ["R1", "R2"], lambda a: a == "R1", public=False)
    _run(tmp_path, db, first, broker=both)
    assert placed == [("Robinhood", "R1")]

    # Robinhood fails pre-flight: Public is still bought, and R2 is not given up.
    second, placed = _real_estate(
        tmp_path / "e2", ["R1", "R2"], public=True, preflight_fails={"Robinhood"}
    )
    _, data = _run(tmp_path, db, second, broker=both)
    assert placed == [("Public", None)]
    assert data["executed_buy_signals"] == []
    assert _account_states(db, "buy") == {"R1": "placed", "R2": "failed"}

    third, placed = _real_estate(tmp_path / "e3", ["R1", "R2"], public=True)
    _, data = _run(tmp_path, db, third, broker=both)
    assert placed == [("Robinhood", "R2")]
    assert data["executed_buy_signals"] == [1]


def test_a_failed_account_discovery_on_a_buy_retry_releases_nothing(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    first, _ = _real_estate(tmp_path / "e1", ["R1", "R2"], lambda a: a == "R1")
    _run(tmp_path, db, first, broker=("Robinhood",))

    # The order's only broker sat out discovery, so nothing is proposed for
    # it; R2 is still listed and must not be given up.
    second, placed = _real_estate(tmp_path / "e2", ["R1", "R2"], discovery_fails=True)
    code, data = _run(tmp_path, db, second, broker=("Robinhood",))
    assert code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert placed == []
    assert [s["broker"] for s in data["discovery_skipped"]] == ["Robinhood"]
    assert _account_states(db, "buy") == {"R1": "placed", "R2": "failed"}

    third, placed = _real_estate(tmp_path / "e3", ["R1", "R2"])
    _, data = _run(tmp_path, db, third, broker=("Robinhood",))
    assert placed == [("Robinhood", "R2")]
    assert data["executed_buy_signals"] == [1]


def test_a_failed_account_discovery_on_a_sell_leaves_that_broker_owed_and_sells_the_rest(tmp_path):
    """Robinhood's holdings read works but its account discovery fails: its
    sell order has no target and is dropped, Public's still sells, and the
    next run sells at Robinhood only. It refused every order in the run."""
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Public", "Robinhood"]')
    held = {
        "Robinhood": {"R1": [{"symbol": "KAPA", "quantity": 5}]},
        "Public": {"a1": [{"symbol": "KAPA", "quantity": 3}]},
    }
    first, placed = _real_estate(
        tmp_path / "e1", ["R1"], public=True, discovery_fails=True, holdings=held
    )
    code, data = _run(tmp_path, db, first)
    assert code == ExitCode.SUCCESS
    assert placed == [("Public", None)]
    assert [s["broker"] for s in data["discovery_skipped"]] == ["Robinhood"]
    assert data["executed_sell_triggers"] == []
    assert _account_states(db, "sell") == {}
    assert data["still_owed"] == [{"kind": "sell", "id": 1, "ticker": "KAPA", "brokers": ["Robinhood"]}]

    # Public's read still shows the shares it sold (stale): it is not read again.
    second, placed = _real_estate(tmp_path / "e2", ["R1"], public=True, holdings=held)
    _, data = _run(tmp_path, db, second)
    assert placed == [("Robinhood", "R1")]
    assert data["executed_sell_triggers"] == [1]


def test_an_unconfigured_broker_is_never_owed(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    engine = FakeEngine()
    _, data = _run(tmp_path, db, engine, broker=("Public", "Tradier"), configured=_configured("Public"))

    assert _proposed(engine) == [("buy", 1, ["Public"], None)]
    assert data["executed_buy_signals"] == [1]


def test_a_broker_owed_and_since_unconfigured_is_released(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    _run(tmp_path, db, FakeEngine(preflight_failures={"Tradier": "halted"}), broker=("Public", "Tradier"))

    engine = FakeEngine()
    _, data = _run(
        tmp_path, db, engine, broker=("Public", "Tradier"), configured=_configured("Public")
    )

    assert engine.calls_to("propose_order") == []
    assert data["executed_buy_signals"] == [1]
    assert any("Tradier" in line and "released" in line for line in data["messages"])


def test_a_source_with_no_configured_broker_stays_pending_and_says_so(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    engine = FakeEngine()
    _, data = _run(tmp_path, db, engine, broker=("Public",), configured=_configured())

    assert engine.calls_to("propose_order") == []
    assert statuses(db, "buy_signals") == {1: "pending"}
    assert any("no configured broker" in line for line in data["messages"])




def test_a_sell_trigger_waits_for_a_broker_whose_holdings_could_not_be_read(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Public", "Tradier"]')

    first = FakeEngine(holdings=_holds({"Public": 3, "Tradier": RuntimeError("login failed")}))
    _, data = _run(tmp_path, db, first)
    assert _proposed(first) == [("sell", 3, ["Public"], None)]
    assert data["executed_sell_triggers"] == []
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}

    # Public's read still shows the shares it sold (a stale read): not sold again.
    second = FakeEngine(holdings=_holds({"Public": 3, "Tradier": 2}))
    _, data = _run(tmp_path, db, second)
    assert second.calls_to("get_holdings") == [{"ticker": "KAPA", "brokers": ["Tradier"]}]
    assert _proposed(second) == [("sell", 2, ["Tradier"], None)]
    assert data["executed_sell_triggers"] == [1]


def test_shares_under_no_account_at_a_scoped_broker_keep_the_trigger_owed(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Public", "Robinhood"]')
    engine = FakeEngine(
        holdings=_holds({"Public": 3, "Robinhood": {"primary": [{"symbol": "KAPA", "quantity": 3}]}})
    )
    _, data = _run(tmp_path, db, engine)

    assert _proposed(engine) == [("sell", 3, ["Public"], None)]
    assert data["executed_sell_triggers"] == []
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_named_accounts_selling_do_not_close_a_broker_that_also_reported_unnamed_shares(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Robinhood"]')
    robinhood = {
        "Robinhood": {
            "R1": [{"symbol": "KAPA", "quantity": 3}],
            "primary": [{"symbol": "KAPA", "quantity": 2}],
        }
    }
    first = FakeEngine(holdings=robinhood)
    _, data = _run(tmp_path, db, first)
    assert _proposed(first) == [("sell", 3, ["Robinhood"], {"Robinhood": ["R1"]})]
    assert data["executed_sell_triggers"] == []
    assert data["still_owed"] == [{"kind": "sell", "id": 1, "ticker": "KAPA", "brokers": ["Robinhood"]}]

    second = FakeEngine(holdings=robinhood)
    _, data = _run(tmp_path, db, second)
    assert second.calls_to("propose_order") == []
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_a_scoped_sell_is_retried_only_in_the_account_that_failed(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Robinhood"]')
    robinhood = {
        "Robinhood": {
            "R1": [{"symbol": "KAPA", "quantity": 3}],
            "R2": [{"symbol": "KAPA", "quantity": 2}],
        }
    }
    first = FakeEngine(
        holdings=robinhood,
        executions=[
            _execution("p1", "sell", [("Robinhood", "R1", True)], "KAPA"),
            _execution("p2", "sell", [("Robinhood", "R2", False)], "KAPA"),
        ],
    )
    _run(tmp_path, db, first)

    second = FakeEngine(holdings=robinhood)
    _, data = _run(tmp_path, db, second)
    assert _proposed(second) == [("sell", 2, ["Robinhood"], {"Robinhood": ["R2"]})]
    assert data["executed_sell_triggers"] == [1]


def test_a_trigger_whose_only_sale_was_one_scoped_account_closes_once_the_rest_is_empty(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Robinhood"]')
    first = FakeEngine(
        holdings={"Robinhood": {"R1": [{"symbol": "KAPA", "quantity": 3}],
                                "R2": [{"symbol": "KAPA", "quantity": 2}]}},
        executions=[
            _execution("p1", "sell", [("Robinhood", "R1", True)], "KAPA"),
            _execution("p2", "sell", [("Robinhood", "R2", False)], "KAPA"),
        ],
    )
    _run(tmp_path, db, first)

    # R2's shares are gone before the retry (sold by hand): nothing is left.
    second = FakeEngine(holdings={"Robinhood": {"R1": [], "R2": []}})
    _, data = _run(tmp_path, db, second)
    assert second.calls_to("propose_order") == []
    assert data["executed_sell_triggers"] == [1]


# --- one pending sell trigger per ticker (the store's rule: test_sell_trigger_store)

STOCK_BACK = "-STOCKS BACK AND LATEST-\nKAPA - {}\n"


def test_a_superseded_trigger_never_sells_twice(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    first = FakeEngine(holdings=_holds({"Public": 3, "Tradier": RuntimeError("down")}))
    _run(tmp_path, db, first, recap=STOCK_BACK.format("Public, Tradier"))
    assert _proposed(first) == [("sell", 3, ["Public"], None)]

    # The recap line changes while Tradier is still owed: the new trigger
    # inherits Public's sale, so only Tradier (and the new Fennel) sell.
    second = FakeEngine(holdings=_holds({"Public": 3, "Tradier": 2, "Fennel": 1}))
    _, data = _run(tmp_path, db, second, recap=STOCK_BACK.format("Public, Tradier, Fennel"))

    sold = sorted((p["brokers"][0], p["qty"]) for p in second.calls_to("propose_order"))
    assert sold == [("Fennel", 1), ("Tradier", 2)]
    assert statuses(db, "pending_sell_triggers") == {1: "superseded", 2: "executed"}
    assert data["executed_sell_triggers"] == [2]


def test_duplicate_triggers_in_an_existing_store_sell_once(tmp_path):
    db = str(tmp_path / "old.sqlite3")
    pre_round5_store(db, [("KAPA", "h1", "pending"), ("KAPA", "h2", "pending")])

    engine = FakeEngine(holdings=_holds({"Public": 3}))
    _, data = _run(tmp_path, db, engine)

    assert _proposed(engine) == [("sell", 3, ["Public"], None)]
    assert data["executed_sell_triggers"] == [2]




def test_a_dry_run_records_nothing_in_the_store(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    RsaService(db).ingest_recap(STOCK_BACK.format("Public"), datetime.now())
    before = rows(db, "SELECT * FROM pending_sell_triggers")

    engine = FakeEngine(holdings=_holds({"Public": 3, "Fennel": 1}))
    exit_code, data = _run(
        tmp_path,
        db,
        engine,
        recap=STOCK_BACK.format("Public, Fennel") + "-UPCOMING BUYS-\nTSLA - 1:10\n",
        dry_run=True,
    )

    assert exit_code == ExitCode.SUCCESS
    assert data["generated_orders"] == 3  # the new trigger's two sells and the buy
    assert data["ingestion"]["new_sell_triggers"] == 1
    assert rows(db, "SELECT * FROM pending_sell_triggers") == before
    assert rows(db, "SELECT * FROM buy_signals") == []
    assert [tuple(r) for r in rows(db, "SELECT COUNT(*) FROM recap_snapshots")] == [(1,)]
    assert rows(db, "SELECT * FROM automation_targets") == []


def test_a_run_with_nothing_to_send_still_reports_what_is_owed(tmp_path):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Tradier"]')
    _, data = _run(tmp_path, db, FakeEngine(holdings=_holds({"Tradier": RuntimeError("down")})))

    assert data["generated_orders"] == 0
    assert any("Holdings lookup failed for KAPA on Tradier" in line for line in data["messages"])
    assert data["still_owed"] == [{"kind": "sell", "id": 1, "ticker": "KAPA", "brokers": ["Tradier"]}]




def _sessions(monkeypatch, outcomes):
    from brokers import session_manager

    async def get_session(name):
        outcome = outcomes[name]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(session_manager, "get_session", get_session)


def test_a_broker_is_configured_when_it_has_a_session_or_its_login_failed(monkeypatch):
    from brokers.errors import BrokerLoginFailed
    from orders.shared_engine import configured_brokers

    _sessions(
        monkeypatch,
        {
            "Public": {"token": "t"},
            "Tradier": BrokerLoginFailed("Tradier", RuntimeError("401")),
            "Schwab": None,
        },
    )
    assert asyncio.run(configured_brokers(["Public", "Tradier", "Schwab"])) == {"Public", "Tradier"}


def test_a_login_that_needs_a_human_stops_the_run(monkeypatch):
    from interaction import InteractionRequired
    from orders.shared_engine import configured_brokers

    _sessions(monkeypatch, {"Public": None, "Firstrade": InteractionRequired("MFA code")})
    with pytest.raises(InteractionRequired):
        asyncio.run(configured_brokers(["Public", "Firstrade"]))



_UNLOADABLE = "ModuleNotFoundError: No module named 'public_sdk'"


def _estate_with_unloadable_public(tmp_path, holdings=None):
    """A real engine built as `from_all_brokers` builds one, over an
    account-scoped Robinhood listing R1 and R2 and a Public whose module
    failed to load. Returns the engine and every (broker, account) placed."""
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import BrokerUnavailable
    from harness import fake_broker, make_core

    placed: list[tuple[str, str | None]] = []

    async def trade(side, qty, ticker, price, account_id=None):
        placed.append(("Robinhood", account_id))
        return True

    async def rh_holdings(ticker=None):
        return holdings or {}

    async def accounts():
        return ["R1", "R2"]

    robinhood = fake_broker(
        "Robinhood",
        trade_fn=trade,
        holdings_fn=rh_holdings,
        list_accounts_fn=accounts,
        account_scoped=True,
    )
    engine = ExecutionEngine.from_brokers(
        {"Robinhood": robinhood, "Public": BrokerUnavailable("Public", _UNLOADABLE)},
        provider=PermissiveAccountStatusProvider(),
        core=make_core(tmp_path),
    )
    return engine, placed


def test_a_broker_that_failed_to_load_stays_owed_and_never_blocks_the_others(tmp_path):
    """The engine holds a broker whose module failed to load as unavailable:
    run 1 places at Robinhood and skips Public with its load failure; run 2
    sends only Public and places nothing."""
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    for run in (1, 2):
        engine, placed = _estate_with_unloadable_public(tmp_path / f"e{run}")
        code, data = _run(tmp_path, db, engine, broker=("Robinhood", "Public"))

        if run == 1:
            assert code == ExitCode.SUCCESS
            assert sorted(placed) == [("Robinhood", "R1"), ("Robinhood", "R2")]
        else:
            # Only Public is owed, and it sat out: nothing to execute.
            assert code == ExitCode.CONFIG_CREDENTIAL_MISSING
            assert placed == []
        (skip,) = data["discovery_skipped"]
        assert skip["broker"] == "Public"
        assert "Public is unavailable" in skip["reason"] and _UNLOADABLE in skip["reason"]
        assert data["still_owed"] == [
            {"kind": "buy", "id": 1, "ticker": "TSLA", "brokers": ["Public"]}
        ]

    assert statuses(db, "buy_signals") == {1: "pending"}
    assert _broker_states(db, "buy") == {"Public": "owed", "Robinhood": "done"}

    # Public loads again: it alone is sent the buy, and the signal closes.
    engine, placed = _real_estate(tmp_path / "e3", ["R1", "R2"], public=True)
    _, data = _run(tmp_path, db, engine, broker=("Robinhood", "Public"))
    assert placed == [("Public", None)]
    assert data["executed_buy_signals"] == [1]
    assert _broker_states(db, "buy") == {"Public": "done", "Robinhood": "done"}


def test_a_sell_owed_at_a_broker_that_failed_to_load_sells_everywhere_else(tmp_path):
    """The holdings read of an unavailable broker is a failed read of that
    broker, with its reason: it stays owed and the others sell."""
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Robinhood", "Public"]')
    engine, placed = _estate_with_unloadable_public(
        tmp_path / "e", holdings={"R1": [{"symbol": "KAPA", "quantity": 5}]}
    )
    code, data = _run(tmp_path, db, engine)

    assert code == ExitCode.SUCCESS
    assert placed == [("Robinhood", "R1")]
    assert any(
        "Holdings lookup failed for KAPA on Public" in line and _UNLOADABLE in line
        for line in data["messages"]
    )
    assert data["still_owed"] == [
        {"kind": "sell", "id": 1, "ticker": "KAPA", "brokers": ["Public"]}
    ]
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}




def _remove_from_registry(monkeypatch, name):
    """As DSPAC was removed (2026-11-15): the spec is gone, so the registry
    neither enables nor knows the name the store still holds."""
    from brokers import registry

    monkeypatch.delitem(registry.BROKERS, name)


def _release_note(db, kind, broker):
    (row,) = rows(
        db,
        "SELECT state, note FROM automation_targets"
        " WHERE kind = ? AND broker = ? AND account_id = ''",
        kind,
        broker,
    )
    return row["state"], row["note"]


def test_a_buy_owed_at_a_removed_broker_is_released_and_closes(tmp_path, monkeypatch):
    """An owed broker the operator can never select again is still checked
    every run; `configured` says it cannot be used, and it is released."""
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    _run(tmp_path, db, FakeEngine(preflight_failures={"Tradier": "halted"}), broker=("Public", "Tradier"))
    assert _broker_states(db, "buy") == {"Public": "done", "Tradier": "owed"}

    _remove_from_registry(monkeypatch, "Tradier")
    second = FakeEngine()
    _, data = _run(tmp_path, db, second, broker=("Public",))

    assert second.calls_to("propose_order") == []
    assert data["executed_buy_signals"] == [1]
    assert statuses(db, "buy_signals") == {1: "executed"}
    assert _release_note(db, "buy", "Tradier") == ("released", "no longer registered")
    assert "⚠ TSLA buy #1: released Tradier, which is no longer registered" in data["messages"]
    assert not any("not selected" in line for line in data["messages"])


def test_a_sell_owed_at_a_removed_broker_is_released_and_closes(tmp_path, monkeypatch):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Public", "Tradier"]')
    _run(tmp_path, db, FakeEngine(holdings=_holds({"Public": 3, "Tradier": RuntimeError("login failed")})))
    assert _broker_states(db, "sell") == {"Public": "done", "Tradier": "owed"}

    _remove_from_registry(monkeypatch, "Tradier")
    _, data = _run(tmp_path, db, FakeEngine(holdings=_holds({"Public": 0})))

    assert data["executed_sell_triggers"] == [1]
    assert statuses(db, "pending_sell_triggers") == {1: "executed"}
    assert _release_note(db, "sell", "Tradier") == ("released", "no longer registered")
    assert "⚠ KAPA sell #1: released Tradier, which is no longer registered" in data["messages"]


def test_a_trigger_naming_a_removed_broker_reports_it_and_sells_the_rest(tmp_path):
    """The removed name is reported and never needed, so the trigger closes
    once the brokers that exist have sold."""
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Public", "DSPAC"]')
    engine = FakeEngine(holdings=_holds({"Public": 3}))
    _, data = _run(tmp_path, db, engine)

    assert [p[2] for p in _proposed(engine)] == [["Public"]]
    assert "⚠ No longer registered, left out: DSPAC" in data["messages"]
    assert data["executed_sell_triggers"] == [1]
    assert _broker_states(db, "sell") == {"Public": "done"}


def test_a_trigger_naming_only_a_removed_broker_says_every_run_what_would_close_it(tmp_path):
    """Nothing was ever needed, so nothing here can close it: every run names
    the removed broker and what would move the trigger."""
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["DSPAC"]')
    for _ in (1, 2):
        engine = FakeEngine(holdings=_holds({}))
        _, data = _run(tmp_path, db, engine)

        assert engine.calls_to("propose_order") == []
        assert "⚠ No longer registered, left out: DSPAC" in data["messages"]
        assert (
            "⚠ KAPA sell #1: no configured broker to send it to; still pending until a "
            "broker for it is configured or a new stock-back line replaces it"
        ) in data["messages"]
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}


_SELL_STUCK = (
    "⚠ KAPA sell #1: every broker it needed was released and nothing was sold; still "
    "pending until a new stock-back line replaces it"
)


def test_a_sell_whose_only_broker_was_released_unconfigured_says_so_every_run(tmp_path):
    """Release is final, so configuring Tradier again moves nothing; every run
    says what would, and `--broker` naming another broker does."""
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Tradier"]')
    _run(tmp_path, db, FakeEngine(holdings=_holds({"Tradier": RuntimeError("down")})))

    _, data = _run(tmp_path, db, FakeEngine(holdings=_holds({})), configured=_configured())
    assert "⚠ KAPA sell #1: released Tradier, which is no longer configured" in data["messages"]
    assert _SELL_STUCK in data["messages"]

    engine = FakeEngine(holdings=_holds({"Tradier": 5}))
    _, data = _run(tmp_path, db, engine)
    assert engine.calls_to("propose_order") == []
    assert _SELL_STUCK in data["messages"]
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}

    _, data = _run(tmp_path, db, FakeEngine(holdings=_holds({"Public": 2})), broker=("Public",))
    assert data["executed_sell_triggers"] == [1]


def test_a_sell_whose_only_broker_was_removed_says_so_every_run(tmp_path, monkeypatch):
    db = str(tmp_path / "s.sqlite3")
    seed_sell(db, "KAPA", '["Tradier"]')
    _run(tmp_path, db, FakeEngine(holdings=_holds({"Tradier": RuntimeError("down")})))
    _remove_from_registry(monkeypatch, "Tradier")

    for run in (2, 3):
        _, data = _run(tmp_path, db, FakeEngine(holdings=_holds({})))
        if run == 2:
            assert "⚠ KAPA sell #1: released Tradier, which is no longer registered" in data["messages"]
        assert _SELL_STUCK in data["messages"]
    assert statuses(db, "pending_sell_triggers") == {1: "pending"}


def test_a_buy_whose_only_broker_was_released_says_so_until_another_is_selected(tmp_path):
    """A buy needs every configured broker a run selects, so it moves again
    once a run selects one it has not given up; until then it says so."""
    stuck = (
        "⚠ TSLA buy #1: every broker it needed was released and nothing was bought; "
        "still pending until a run selects a configured broker it has not given up"
    )
    db = str(tmp_path / "s.sqlite3")
    seed_buys(db, "TSLA")
    _run(tmp_path, db, FakeEngine(preflight_failures={"Tradier": "halted"}), broker=("Tradier",))

    _, data = _run(tmp_path, db, FakeEngine(), broker=("Tradier",), configured=_configured())
    assert stuck in data["messages"]
    engine = FakeEngine()
    _, data = _run(tmp_path, db, engine, broker=("Tradier",))
    assert engine.calls_to("propose_order") == []
    assert stuck in data["messages"]

    _, data = _run(tmp_path, db, FakeEngine(), broker=("Public",))
    assert data["executed_buy_signals"] == [1]


def test_configured_brokers_never_logs_in_to_a_name_the_registry_does_not_enable(monkeypatch):
    from orders.shared_engine import configured_brokers

    _sessions(monkeypatch, {"Public": {"token": "t"}})
    assert asyncio.run(configured_brokers(["Public", "DSPAC"])) == {"Public"}


def test_an_unknown_sell_outcome_holds_its_broker_and_the_other_brokers_still_sell(tmp_path):
    """Robinhood's two accounts hold different quantities, so it gets two
    orders. The first one's outcome is unknown: the second is not sent, and
    Tradier's sell still is."""
    db = str(tmp_path / 's.db')
    unknown = PlaceResult('Robinhood', 'R1', False, False, 'k', reason='broker_sdk_failure')
    engine = FakeEngine(
        holdings=_holds({
            'Robinhood': {
                'R1': [{'symbol': 'KAPA', 'quantity': 1}],
                'R2': [{'symbol': 'KAPA', 'quantity': 2}],
            },
            'Tradier': 3,
        }),
        executions=[ExecutionResult('p1', False, 'KAPA', 'sell', 1, legs=(unknown,))],
    )
    code, data = _run(tmp_path, db, engine, recap=STOCK_BACK.format('Robinhood and Tradier'))

    proposed = {f"p{i}": p for i, p in enumerate(_proposed(engine), 1)}
    assert [proposed[c['proposal_id']][2] for c in engine.calls_to('execute_order')] == [
        ['Robinhood'], ['Tradier'],
    ]
    assert engine.calls_to('withdraw_proposal') == [{'proposal_id': 'p2'}]
    assert code == ExitCode.PARTIAL_BROKER_FAILURE
    assert data['held'][0]['brokers'] == ['Robinhood']
    assert any('Robinhood not sent' in m for m in data['messages'])
    assert data['results']['successful'] == 1


def test_a_lost_claim_beside_a_skipped_broker_is_a_failure_and_is_printed(
    tmp_path, monkeypatch, capsys
):
    """Nothing placed or failed and one broker skipped would otherwise read as
    missing configuration (exit 3)."""
    db = str(tmp_path / 's.db')
    monkeypatch.setattr(RsaService, 'claim_targets', lambda *a, **k: False)
    engine = FakeEngine(
        holdings=_holds({'Public': 1, 'Tradier': 1}), preflight_failures={'Tradier': 'closed'}
    )
    code, _ = _run(
        tmp_path, db, engine, recap=STOCK_BACK.format('Public and Tradier'), output_format='text'
    )
    assert code == ExitCode.FULL_BROKER_FAILURE
    assert not engine.calls_to('execute_order')
    assert 'Public not sent' in capsys.readouterr().out
