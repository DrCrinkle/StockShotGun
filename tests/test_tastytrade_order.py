"""TastyTrade order construction: the quantity sent is the quantity asked for."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace

from brokers import registry, tastytrade
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from execution.in_process import resolve_broker
from harness import make_core


class _FakeEquity:
    def build_leg(self, quantity, action):
        return {"quantity": quantity, "action": action}


def _built_quantity(monkeypatch, qty):
    async def fake_get(session, ticker):
        return _FakeEquity()

    captured = {}

    def fake_new_order(**kwargs):
        captured.update(kwargs)
        return kwargs

    monkeypatch.setattr(tastytrade.Equity, "get", fake_get)
    monkeypatch.setattr(tastytrade, "NewOrder", fake_new_order)
    asyncio.run(tastytrade._build_order(None, "sell", qty, "OPHI", None))
    return captured["legs"][0]["quantity"]


def test_fractional_float_quantity_keeps_its_decimal_digits(monkeypatch):
    # Decimal(0.6) is 0.59999999999999997779..., which TastyTrade rejects
    # with fractional_equity_invalid_fractional_precision.
    assert _built_quantity(monkeypatch, 0.6) == Decimal("0.6")
    assert _built_quantity(monkeypatch, 0.14285) == Decimal("0.14285")


def test_one_proposed_account_means_one_sdk_order(monkeypatch):
    _built_quantity(monkeypatch, 1)
    sent = []

    async def fetch(session, account_number):
        async def place(client, order, dry_run):
            sent.append((account_number, order['price'], dry_run))
            return SimpleNamespace(order=SimpleNamespace(status=SimpleNamespace(value='Received')))
        return SimpleNamespace(account_number=account_number, place_order=place)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    session = {'client_session': object(), 'account_ids': ['A', 'B']}
    assert asyncio.run(tastytrade.tastyTrade(session, 'buy', 1, 'XYZ', 5, account_id='B'))
    assert not asyncio.run(tastytrade.tastyTrade(session, 'buy', 1, 'XYZ', 5, account_id='other'))
    assert sent == [('B', Decimal('-5'), False)]


def _engine(tmp_path, monkeypatch, broker_sessions, place):
    """An engine over TastyTrade's one account, "A", which orders through `place`."""
    _built_quantity(monkeypatch, 1)

    async def fetch(client, account_number):
        return SimpleNamespace(account_number=account_number, place_order=place)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    broker_sessions['TastyTrade'] = {'client_session': object(), 'account_ids': ['A']}
    spec = registry.get('TastyTrade')
    assert spec is not None
    return ExecutionEngine.from_brokers({'TastyTrade': resolve_broker(spec)}, core=make_core(tmp_path),
                                        provider=PermissiveAccountStatusProvider())


def test_filled_without_detail_is_a_confirmed_placement_requiring_review(tmp_path, monkeypatch, broker_sessions):
    async def place(*args, **kwargs):
        return SimpleNamespace(order=SimpleNamespace(status=SimpleNamespace(value='Filled'), legs=[]))

    monkeypatch.setenv('SSG_MAX_FILL_DEVIATION_PCT', '2')
    engine = _engine(tmp_path, monkeypatch, broker_sessions, place)
    proposal = asyncio.run(engine.propose_order(ticker='XYZ', qty=1, side='buy', price=5, dry_run=False))
    result = asyncio.run(engine.execute_order(proposal_id=proposal['proposal_id'], dry_run=False))
    assert result.legs[0].ok
    assert engine.core.audit.risk_state()[0] == 'missing_fill_details'
    assert not any(row['kind'] == 'fill' for row in engine.core.audit.records())


def _filled_order(fill):
    from tastytrade.order import OrderAction, OrderStatus, InstrumentType
    leg = SimpleNamespace(symbol='XYZ', action=OrderAction.BUY_TO_OPEN, quantity=1,
                          instrument_type=InstrumentType.EQUITY, remaining_quantity=0, fills=[fill])
    return SimpleNamespace(order=SimpleNamespace(account_number='A', id=17, legs=[leg], status=OrderStatus.FILLED))


def test_immediate_fill_is_linked_to_leg_without_guessing_quote(tmp_path, monkeypatch, broker_sessions):
    async def place(*args, **kwargs):
        fill = SimpleNamespace(fill_id='confirmed', quantity=1, fill_price=4.75)
        return _filled_order(fill)

    monkeypatch.setenv('SSG_MAX_FILL_DEVIATION_PCT', '2')
    engine = _engine(tmp_path, monkeypatch, broker_sessions, place)

    async def run():
        plan = await engine.propose_order(ticker='XYZ', qty=1, side='buy', price=5, dry_run=False)
        return await engine.execute_order(proposal_id=plan['proposal_id'], dry_run=False)
    result = asyncio.run(run())
    assert result.legs[0].ok
    fill, = [event for event in engine.core.audit.records() if event['kind'] == 'fill']
    assert fill['extra']['idempotency_key'] == result.legs[0].idempotency_key
    assert fill['extra']['price'] == 4.75
    assert fill['extra']['quote'] is None
    assert engine.core.audit.risk_state()[0] == 'missing_fill_reference'


def test_missing_order_id_keeps_valid_immediate_fill_and_halts(tmp_path, monkeypatch, broker_sessions):
    async def place(*args, **kwargs):
        receipt = _filled_order(SimpleNamespace(fill_id='known', quantity=1, fill_price=4.75))
        receipt.order.id = -1
        return receipt

    engine = _engine(tmp_path, monkeypatch, broker_sessions, place)
    plan = asyncio.run(engine.propose_order(ticker='XYZ', qty=1, price=5, side='buy', dry_run=False))
    (placed,) = asyncio.run(engine.execute_order(proposal_id=plan['proposal_id'], dry_run=False)).legs
    assert placed.ok and engine.core.audit.risk_state()[0] == 'missing_fill_details'
    assert [e['extra']['fill_id'] for e in engine.core.audit.records() if e['kind'] == 'fill'] == ['known']


def test_unrecordable_fill_leaves_the_order_placed_and_halts(tmp_path, monkeypatch, broker_sessions):
    async def place(*args, **kwargs):
        fill = SimpleNamespace(fill_id='confirmed', quantity=1, fill_price=0)
        return _filled_order(fill)

    engine = _engine(tmp_path, monkeypatch, broker_sessions, place)

    async def run():
        plan = await engine.propose_order(ticker='XYZ', qty=1, side='buy', price=5, dry_run=False)
        return await engine.execute_order(proposal_id=plan['proposal_id'], dry_run=False)

    (leg,) = asyncio.run(run()).legs
    assert leg.ok
    assert 'Invalid fill' in (leg.detail or '')
    assert engine.core.audit.risk_state()[0] == 'unrecorded_fill'
    assert engine.core.audit.verify()[0]


def test_delayed_fill_sync_survives_restart_and_never_replaces(tmp_path, monkeypatch, broker_sessions):
    from agentic import cli
    from orders.shared_engine import live_engine
    from tastytrade.order import OrderAction, OrderStatus, InstrumentType
    import pytest
    from enforcement import GateError

    _built_quantity(monkeypatch, 1)
    monkeypatch.setenv('SSG_STATE_DIR', str(tmp_path))
    broker_sessions['TastyTrade'] = {'client_session': object(), 'account_ids': ['A']}
    broker_sessions['Fennel'] = {'account_ids': ['B']}
    placed, reads = [], []
    leg = SimpleNamespace(symbol='XYZ', action=OrderAction.SELL_TO_CLOSE, quantity=2,
                          remaining_quantity=2, instrument_type=InstrumentType.EQUITY, fills=[])
    order = SimpleNamespace(account_number='A', id=17, status=OrderStatus.LIVE, legs=[leg])

    async def place(*args, **kwargs):
        placed.append(17)
        return SimpleNamespace(order=order)

    async def lookup(client, order_id):
        reads.append(order_id)
        return order

    async def fetch(client, account_number):
        return SimpleNamespace(account_number=account_number, place_order=place, get_order=lookup)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    engine = live_engine()
    args = dict(ticker='XYZ', qty=2, price=5, side='sell', dry_run=False, brokers=['TastyTrade'])
    plan = asyncio.run(engine.propose_order(**args))
    result = asyncio.run(engine.execute_order(proposal_id=plan['proposal_id'], dry_run=False))
    assert result.legs[0].ok and engine.core.audit.risk_state()[0] is None
    key = result.legs[0].idempotency_key
    leg.fills.append(SimpleNamespace(fill_id='part', quantity=1, fill_price=5.10))
    leg.remaining_quantity = 1
    restarted = live_engine()
    order.account_number = 'wrong'
    with pytest.raises(GateError, match='fill'):
        asyncio.run(restarted.propose_order(**args))
    assert not any(e['kind'] == 'fill' for e in restarted.core.audit.records())
    order.account_number = 'A'
    asyncio.run(restarted.propose_order(**args))
    assert [e['extra']['fill_id'] for e in restarted.core.audit.records() if e['kind'] == 'fill'] == ['part']
    order.status = OrderStatus.FILLED
    leg.remaining_quantity = 0
    leg.fills.append(SimpleNamespace(fill_id='final', quantity=1, fill_price=5.20))
    assert cli.run(['--json', 'sync-fills'], engine=restarted) == 0
    assert cli.run(['--json', 'sync-fills'], engine=restarted) == 0
    fills = [e['extra'] for e in restarted.core.audit.records() if e['kind'] == 'fill']
    assert [(f['idempotency_key'], f['fill_id'], f['price']) for f in fills] == [
        (key, 'part', 5.1), (key, 'final', 5.2)]
    assert reads == [17, 17, 17] and placed == [17]
    assert restarted.core.audit.verify()[0]


def test_delayed_buy_fill_then_cancel_releases_only_with_complete_evidence(tmp_path, monkeypatch, broker_sessions):
    from tastytrade.order import OrderStatus
    from enforcement import GateError
    import pytest

    receipt = _filled_order(SimpleNamespace(fill_id='first', quantity=0.25, fill_price=4.9))
    order = receipt.order
    order.status = OrderStatus.CONTINGENT
    leg = order.legs[0]
    fills, leg.fills, leg.remaining_quantity = leg.fills, [], 1

    async def place(*args, **kwargs):
        return receipt

    engine = _engine(tmp_path, monkeypatch, broker_sessions, place)
    plan = asyncio.run(engine.propose_order(ticker='XYZ', qty=1, price=5, side='buy', dry_run=False))
    (placed,) = asyncio.run(engine.execute_order(proposal_id=plan['proposal_id'], dry_run=False)).legs
    assert placed.ok

    async def lookup(client, order_id):
        assert order_id == 17
        return order

    async def fetch(client, account_number):
        return SimpleNamespace(account_number=account_number, get_order=lookup)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    order.status = OrderStatus.CANCELLED
    leg.remaining_quantity = None
    leg.fills = fills
    with pytest.raises(GateError, match='reconcile fills'):
        asyncio.run(engine.sync_fills())
    assert engine.core.audit.risk_state()[0] == 'unrecorded_fill'
    leg.remaining_quantity = Decimal('0.75')
    assert asyncio.run(engine.sync_fills()) == {'checked': 1, 'recorded': 0, 'pending': 0}
    assert engine.core.audit.risk_state()[0] == 'unrecorded_fill'
    fill, = [row for row in engine.core.audit.records() if row['kind'] == 'fill']
    assert fill['extra']['qty'] == 0.25


def test_untrackable_live_sell_is_excluded_even_for_an_old_proposal(tmp_path, monkeypatch, broker_sessions):
    from orders.shared_engine import live_engine
    from enforcement import GateError
    import pytest

    monkeypatch.setenv('SSG_STATE_DIR', str(tmp_path))
    broker_sessions['Fennel'] = {'account_ids': ['B']}
    engine = live_engine()
    args = dict(ticker='XYZ', qty=1, price=5, side='sell', dry_run=False, brokers=['Fennel'])
    with pytest.raises(GateError, match='fill lookup'):
        asyncio.run(engine.propose_order(**args))
    engine.provider = PermissiveAccountStatusProvider()
    old = asyncio.run(engine.propose_order(**args))
    engine.provider = None
    result = asyncio.run(engine.execute_order(proposal_id=old['proposal_id'], dry_run=False))
    assert not result.legs[0].ok and 'fill lookup' in result.legs[0].detail


def test_whole_share_quantity_is_unchanged(monkeypatch):
    assert _built_quantity(monkeypatch, 1) == Decimal("1")
    assert _built_quantity(monkeypatch, 1.0) == Decimal("1")
