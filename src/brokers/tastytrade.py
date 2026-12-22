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
)
from .base import retry_operation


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
    from .accounts import ConfirmedFills
    fills = tuple((f.fill_id, float(f.quantity), float(f.fill_price))
                  for leg in getattr(placed.order, 'legs', ()) for f in (leg.fills or []))
    if fills or placed.order.status.value == 'Filled':
        return ConfirmedFills(fills)
    return placed.order.status.value in ('Received', 'Routed')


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
    # A conservative lower bound for cash accounts, never total buying power.
    amounts = [float(value) for value in (balance.cash_balance, balance.cash_available_to_withdraw,
                                         balance.available_trading_funds)]
    if not all(math.isfinite(v) for v in amounts):
        raise ValueError('invalid balance')
    positions = await account.get_positions(client)
    quantity = 0.0
    for position in positions:
        if position.symbol.upper() == ticker.upper():
            if position.quantity_direction not in ('Long', 'Short'):
                raise ValueError('unknown position direction')
            quantity += float(position.quantity) * (-1 if position.quantity_direction == 'Short' else 1)
    return min(amounts), status.day_trade_count, quantity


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
    """Get holdings from TastyTrade."""

    session = session['client_session'] if isinstance(session, dict) else session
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
