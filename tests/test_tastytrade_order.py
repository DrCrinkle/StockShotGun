"""TastyTrade order construction: the quantity sent is the quantity asked for."""

import asyncio
from decimal import Decimal

from brokers import tastytrade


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
    from types import SimpleNamespace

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


def test_filled_without_detail_is_a_confirmed_placement_requiring_review(tmp_path, monkeypatch, broker_sessions):
    from types import SimpleNamespace
    from brokers import registry
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import resolve_broker
    from harness import make_core

    _built_quantity(monkeypatch, 1)
    async def place(*args, **kwargs):
        return SimpleNamespace(order=SimpleNamespace(status=SimpleNamespace(value='Filled'), legs=[]))
    async def fetch(client, account_number):
        return SimpleNamespace(account_number=account_number, place_order=place)
    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    monkeypatch.setenv('SSG_MAX_FILL_DEVIATION_PCT', '2')
    broker_sessions['TastyTrade'] = {'client_session': object(), 'account_ids': ['A']}
    spec = registry.get('TastyTrade')
    assert spec is not None
    engine = ExecutionEngine.from_brokers({'TastyTrade': resolve_broker(spec)}, core=make_core(tmp_path),
                                          provider=PermissiveAccountStatusProvider())
    proposal = asyncio.run(engine.propose_order(ticker='XYZ', qty=1, side='buy', price=5, dry_run=False))
    result = asyncio.run(engine.execute_order(proposal_id=proposal['proposal_id'], dry_run=False))
    assert result.legs[0].ok
    assert engine.core.audit.risk_state()[0] == 'missing_fill_details'
    assert not any(row['kind'] == 'fill' for row in engine.core.audit.records())


def test_immediate_fill_is_linked_to_leg_without_guessing_quote(tmp_path, monkeypatch, broker_sessions):
    from types import SimpleNamespace
    from brokers import registry
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import resolve_broker
    from harness import make_core

    _built_quantity(monkeypatch, 1)
    async def place(*args, **kwargs):
        fill = SimpleNamespace(fill_id='confirmed', quantity=1, fill_price=4.75)
        return SimpleNamespace(order=SimpleNamespace(status=SimpleNamespace(value='Filled'),
                                                     legs=[SimpleNamespace(fills=[fill])]))

    async def fetch(client, account_number):
        return SimpleNamespace(account_number=account_number, place_order=place)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    monkeypatch.setenv('SSG_MAX_FILL_DEVIATION_PCT', '2')
    broker_sessions['TastyTrade'] = {'client_session': object(), 'account_ids': ['A']}
    spec = registry.get('TastyTrade')
    assert spec is not None
    engine = ExecutionEngine.from_brokers({'TastyTrade': resolve_broker(spec)}, core=make_core(tmp_path),
                                          provider=PermissiveAccountStatusProvider())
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


def test_unrecordable_fill_leaves_the_order_placed_and_halts(tmp_path, monkeypatch, broker_sessions):
    from types import SimpleNamespace
    from brokers import registry
    from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
    from execution.in_process import resolve_broker
    from harness import make_core

    _built_quantity(monkeypatch, 1)

    async def place(*args, **kwargs):
        fill = SimpleNamespace(fill_id='confirmed', quantity=1, fill_price=0)
        return SimpleNamespace(order=SimpleNamespace(status=SimpleNamespace(value='Filled'),
                                                     legs=[SimpleNamespace(fills=[fill])]))

    async def fetch(client, account_number):
        return SimpleNamespace(account_number=account_number, place_order=place)

    monkeypatch.setattr(tastytrade.Account, 'get', fetch)
    broker_sessions['TastyTrade'] = {'client_session': object(), 'account_ids': ['A']}
    spec = registry.get('TastyTrade')
    assert spec is not None
    engine = ExecutionEngine.from_brokers({'TastyTrade': resolve_broker(spec)}, core=make_core(tmp_path),
                                          provider=PermissiveAccountStatusProvider())

    async def run():
        plan = await engine.propose_order(ticker='XYZ', qty=1, side='buy', price=5, dry_run=False)
        return await engine.execute_order(proposal_id=plan['proposal_id'], dry_run=False)

    (leg,) = asyncio.run(run()).legs
    assert leg.ok
    assert 'Invalid fill' in (leg.detail or '')
    assert engine.core.audit.risk_state()[0] == 'unrecorded_fill'
    assert engine.core.audit.verify()[0]


def test_whole_share_quantity_is_unchanged(monkeypatch):
    assert _built_quantity(monkeypatch, 1) == Decimal("1")
    assert _built_quantity(monkeypatch, 1.0) == Decimal("1")
