"""TastyTrade broker integration."""

import asyncio
import os
import math
from decimal import Decimal
from tastytrade import Session, Account
from tastytrade.instruments import Equity
from tastytrade.order import (
    NewOrder,
    OrderTimeInForce,
    OrderType,
    OrderAction,
    InstrumentType,
    OrderStatus,
)
from .base import retry_operation
from .accounts import ConfirmedFills


async def _build_order(session, side, qty, ticker, price) -> NewOrder:
    """The one order Trade places and Validate dry-runs."""
    symbol = await Equity.get(session, ticker)
    action = OrderAction.BUY_TO_OPEN if side == "buy" else OrderAction.SELL_TO_CLOSE
    # str() first: Decimal(0.6) carries the float's binary expansion (53
    # digits), which TastyTrade rejects as an invalid fractional precision.
    leg = symbol.build_leg(Decimal(str(qty)), action)
    # TastyTrade signs a limit price by cash flow: negative to pay, positive
    # to receive.
    price_value = None
    if price:
        price_value = Decimal(f"-{price}") if side == "buy" else Decimal(f"{price}")
    return NewOrder(
        time_in_force=OrderTimeInForce.DAY,
        order_type=OrderType.LIMIT if price else OrderType.MARKET,
        legs=[leg],
        price=price_value,
    )


async def tastyTrade(session, side, qty, ticker, price, account_id):
    """Place just the leg that passed the per-account checks. Never retry a placement."""
    if not account_id or account_id not in session['account_ids']:
        return False
    client = session['client_session']
    account = await Account.get(client, account_id)
    if account.account_number != account_id:
        return False
    order = await _build_order(client, side, qty, ticker, price)
    placed = await account.place_order(client, order, dry_run=False)
    receipt = placed.order
    if receipt.status == OrderStatus.REJECTED and not any(leg.fills for leg in receipt.legs):
        return False
    order_id = getattr(receipt, 'id', None)
    if type(order_id) is not int or order_id <= 0:
        # Immediate fills still belong to this placement, but it cannot be polled later.
        order_id = None
    try:
        return _order_evidence(receipt, account_id, order_id, ticker, side, qty)
    except (ValueError, ArithmeticError, TypeError, AttributeError):
        # Acceptance survives malformed details. Retain the ID for recovery.
        return ConfirmedFills((), order_id, incomplete=True)


def _order_evidence(order, account_id, order_id, ticker, side, qty) -> ConfirmedFills:
    if order.account_number != account_id or (order_id is not None and order.id != order_id) or len(order.legs) != 1:
        raise ValueError('Unexpected broker order identity')
    leg = order.legs[0]
    action = OrderAction.BUY_TO_OPEN if side == 'buy' else OrderAction.SELL_TO_CLOSE
    requested = Decimal(str(qty))
    if (leg.symbol != ticker or leg.instrument_type != InstrumentType.EQUITY or leg.action != action
            or leg.quantity != requested or getattr(order, 'replacing_order_id', None)
            or getattr(order, 'replaces_order_id', None) or getattr(order, 'edited', False)):
        raise ValueError('Order terms changed')
    fills = tuple((f.fill_id, float(f.quantity), float(f.fill_price)) for f in leg.fills or ())
    filled = sum((Decimal(str(f.quantity)) for f in leg.fills or ()), Decimal(0))
    if len({f[0] for f in fills}) != len(fills) or filled > requested:
        raise ValueError('Inconsistent broker fill history')
    terminal = order.status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.REJECTED)
    remaining = leg.remaining_quantity
    incomplete = order_id is None or (remaining is not None and filled + remaining != requested)
    if order.status == OrderStatus.FILLED:
        incomplete |= filled != requested
    elif terminal and remaining is None:
        incomplete = True
    return ConfirmedFills(fills, order_id, terminal and not incomplete, incomplete)


async def tastyFillLookup(session, account_id, order_id, ticker, side, qty) -> ConfirmedFills:
    """Look up only the accepted account/order pair, never the latest order for a ticker."""
    if account_id not in session['account_ids'] or type(order_id) is not int or order_id <= 0:
        raise ValueError('Invalid order identity')
    client = session['client_session']
    account = await Account.get(client, account_id)
    if account.account_number != account_id:
        raise ValueError('Account mismatch')
    order = await account.get_order(client, order_id)
    return _order_evidence(order, account_id, order_id, ticker, side, qty)


async def tastyAccountSnapshot(session, account_id, ticker):
    """Use only cash accounts with no pending cash. Never use margin buying power."""
    if not account_id or account_id not in session['account_ids']:
        raise ValueError('account not listed')
    client = session['client_session']
    account = await Account.get(client, account_id)
    if account.account_number != account_id or account.margin_or_cash.lower() != 'cash':
        raise ValueError('unverified cash account')
    balance = await account.get_balances(client)
    status = await account.get_trading_status(client)
    if (balance.account_number != account_id or status.account_number != account_id
            or status.is_closed or status.is_frozen or status.is_closing_only or balance.pending_cash != 0):
        raise ValueError('account data unavailable for opening trades')
    # The broker defines cash-balance as settled cash (Positions & Balances).
    # The other two limits can only reduce it. Never round funds up at the float boundary.
    amounts = [Decimal(str(value)) for value in (balance.cash_balance, balance.cash_available_to_withdraw,
                                                 balance.available_trading_funds)]
    if not all(amount.is_finite() for amount in amounts):
        raise ValueError('invalid balance')
    available = min(amounts)
    cash = float(available)
    if Decimal(str(cash)) > available:
        cash = math.nextafter(cash, -math.inf)
    positions = await account.get_positions(client)
    quantity = 0.0
    for position in positions:
        if position.symbol.upper() == ticker.upper():
            if position.quantity_direction not in ('Long', 'Short'):
                raise ValueError('unknown position direction')
            quantity += float(position.quantity) * (-1 if position.quantity_direction == 'Short' else 1)
    return cash, status.day_trade_count, quantity


async def tastyValidate(session, side, qty, ticker, price):
    """Validate order via TastyTrade dry-run.

    Returns:
        (True, ""): Order is valid
        (False, reason): Order would fail
    """

    session = session['client_session'] if isinstance(session, dict) else session
    accounts = await Account.get(session)
    if not accounts:
        return (False, "No accounts found")

    order = await _build_order(session, side, qty, ticker, price)
    await accounts[0].place_order(session, order, dry_run=True)
    return (True, "")


async def tastyGetHoldings(session, ticker=None):

    session = session['client_session']
    accounts = await Account.get(session)

    holdings_data = {}
    for account in accounts:
        positions = await account.get_positions(session)
        if positions is None:
            raise RuntimeError('TastyTrade did not return positions for an account')

        formatted_positions = []
        for position in positions:
            if ticker and position.symbol != ticker:
                continue

            formatted_positions.append(
                {
                    "symbol": position.symbol,
                    "quantity": float(position.quantity),
                    "cost_basis": float(position.average_open_price),
                    "current_value": float(position.close_price)
                    * float(position.quantity),
                }
            )

        holdings_data[account.account_number] = formatted_positions

    return holdings_data


async def get_tastytrade_session():
    async def _create_tastytrade_session():
        # Session() is synchronous and blocks on network I/O
        return await asyncio.to_thread(
            Session, os.getenv("TASTY_CLIENT_SECRET"), os.getenv("TASTY_REFRESH_TOKEN")
        )

    session = await retry_operation(_create_tastytrade_session)
    accounts = await Account.get(session)
    print("✓ TastyTrade session initialized")
    return {'client_session': session, 'account_ids': [account.account_number for account in accounts]}
