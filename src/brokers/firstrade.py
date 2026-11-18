"""Firstrade broker integration."""

import settings
import interaction
import asyncio
import os
from dataclasses import dataclass
from typing import Any

from firstrade import account as ft_account, order, symbols
from brokers.base import retry_operation


@dataclass(frozen=True)
class _FirstradeOrder:
    """What Trade places and Validate dry-runs, minus the account."""

    params: dict[str, Any]  # place_order keyword arguments
    # Shares bought only to meet the sub-$1 minimum, sold straight back.
    excess_qty: float
    last: float  # the quote the order was priced from


async def _build_order(ft_ss, ft_accounts, side, qty, ticker, price) -> _FirstradeOrder:
    """Firstrade refuses market orders under $1 and buys under $1 in lots of
    at least 100 shares, so a sub-$1 order is a limit one cent through the
    last price, and a small buy is topped up to 100 with the excess resold."""
    symbol_data = await asyncio.to_thread(
        symbols.SymbolQuote, ft_ss, ft_accounts.account_numbers[0], ticker
    )
    last = symbol_data.last
    quantity = qty
    excess_qty = 0
    if last < 1.00:
        if side == "buy":
            quantity = max(qty, 100)
            excess_qty = quantity - qty
        price_type = order.PriceType.LIMIT
        if price is None:
            price = last + 0.01 if side == "buy" else last - 0.01
    else:
        price_type = order.PriceType.MARKET if price is None else order.PriceType.LIMIT
    params = {
        "symbol": ticker,
        "price_type": price_type,
        "order_type": order.OrderType.BUY if side == "buy" else order.OrderType.SELL,
        "quantity": quantity,
        "duration": order.Duration.DAY,
        "price": price,
    }
    return _FirstradeOrder(params=params, excess_qty=excess_qty, last=last)


async def firstradeTrade(ft_ss, side, qty, ticker, price):
    """Execute a trade on Firstrade.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
    """

    ft_accounts = await asyncio.to_thread(ft_account.FTAccountData, ft_ss)
    built = await _build_order(ft_ss, ft_accounts, side, qty, ticker, price)
    adjusted_qty = built.params["quantity"]
    sell_qty = built.excess_qty

    ft_order = await asyncio.to_thread(order.Order, ft_ss)

    success_count = 0

    for account_number in ft_accounts.account_numbers:
        try:
            order_params = {**built.params, "account": account_number, "dry_run": False}

            order_conf = await asyncio.to_thread(ft_order.place_order, **order_params)

            if order_conf.get("message") == "Normal":
                print(
                    f"Order for {adjusted_qty} shares of {ticker} placed on Firstrade account {account_number} successfully."
                )
                print(f"Order ID: {order_conf.get('result').get('order_id')}.")
                success_count += 1

                if sell_qty > 0:
                    sell_params = {
                        **order_params,
                        "order_type": order.OrderType.SELL,
                        "quantity": sell_qty,
                        "price": built.last - 0.01,
                    }

                    sell_conf = await asyncio.to_thread(
                        ft_order.place_order, **sell_params
                    )

                    if sell_conf.get("message") == "Normal":
                        print(
                            f"Sell order for excess {sell_qty} shares on Firstrade account {account_number} placed successfully."
                        )
                        print(
                            f"Sell Order ID: {sell_conf.get('result').get('order_id')}."
                        )
                    else:
                        print(
                            f"Failed to place sell order for excess shares on Firstrade account {account_number}."
                        )
                        print(sell_conf)
            else:
                print(f"Failed to place order for {ticker} on Firstrade account {account_number}.")
                print(order_conf)
        except Exception as e:
            print(
                f"An error occurred while placing order for {ticker} on Firstrade account {account_number}: {e}"
            )

    return success_count > 0


async def firstradeValidate(ft_ss, side, qty, ticker, price):
    """Validate order via Firstrade dry-run.

    Returns:
        (True, ""): Order is valid
        (False, reason): Order would fail
    """

    ft_accounts = await asyncio.to_thread(ft_account.FTAccountData, ft_ss)
    built = await _build_order(ft_ss, ft_accounts, side, qty, ticker, price)
    ft_order = await asyncio.to_thread(order.Order, ft_ss)
    order_conf = await asyncio.to_thread(
        ft_order.place_order,
        account=ft_accounts.account_numbers[0],
        dry_run=True,
        **built.params,
    )

    if isinstance(order_conf, dict):
        if order_conf.get("error"):
            msg = order_conf["error"]
            if isinstance(msg, dict):
                msg = msg.get("message", str(msg))
            return (False, str(msg)[:100])
        if order_conf.get("statusCode") and order_conf["statusCode"] != 200:
            msg = order_conf.get("message", "Validation failed")
            return (False, str(msg)[:100])

    return (True, "")


async def firstradeGetHoldings(ft_ss, ticker=None):
    """Get holdings from Firstrade."""

    try:
        ft_accounts = await asyncio.to_thread(ft_account.FTAccountData, ft_ss)
        holdings_data = {}

        for account_number in ft_accounts.account_numbers:
            positions = await asyncio.to_thread(
                ft_accounts.get_positions, account_number
            )
            # The SDK returns the reply body whatever the HTTP status; every
            # reply carries "error", empty on success.
            if not isinstance(positions, dict) or positions.get("error"):
                reason = positions.get("error") if isinstance(positions, dict) else positions
                raise RuntimeError(
                    f"Firstrade positions for account {account_number}: {reason}"
                )

            formatted_positions = []
            for position in positions.get("items", []):
                symbol = position.get("symbol")
                quantity = float(position.get("quantity", 0))
                cost_basis = float(position.get("cost", 0))
                current_value = float(position.get("market_value", 0))

                if ticker and symbol.upper() != ticker.upper():
                    continue

                formatted_positions.append(
                    {
                        "symbol": symbol,
                        "quantity": quantity,
                        "cost_basis": cost_basis,
                        "current_value": current_value,
                    }
                )

            if formatted_positions:
                holdings_data[account_number] = formatted_positions

        return holdings_data

    except Exception as e:
        raise RuntimeError(f"Error getting Firstrade holdings: {e}") from e


async def get_firstrade_session():
    async def _create_firstrade_session():
        return await asyncio.to_thread(
            ft_account.FTSession,
            username=os.getenv("FIRSTRADE_USER"),
            password=os.getenv("FIRSTRADE_PASS"),
            mfa_secret=os.getenv("FIRSTRADE_MFA"),
            profile_path=f"{settings.TOKENS_DIR}/",
        )

    ft_ss = await retry_operation(_create_firstrade_session)
    if await asyncio.to_thread(ft_ss.login):
        code = await interaction.ask("Please enter the pin sent to your email/phone: ")
        await asyncio.to_thread(ft_ss.login_two, code)
    print("✓ Firstrade session initialized")
    return ft_ss
