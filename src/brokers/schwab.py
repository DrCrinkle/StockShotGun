"""Schwab broker integration."""

import asyncio
import os
import traceback
from schwab import auth
from schwab.orders.equities import (
    equity_buy_limit,
    equity_buy_market,
    equity_sell_limit,
    equity_sell_market,
)
from .base import retry_operation, format_qty


_ORDER_TEMPLATES = {
    ("buy", True): equity_buy_limit,
    ("buy", False): equity_buy_market,
    ("sell", True): equity_sell_limit,
    ("sell", False): equity_sell_market,
}


def _build_order(side, qty, ticker, price):
    """The one order Trade places and Validate previews."""
    template = _ORDER_TEMPLATES.get((side.lower(), bool(price)))
    if template is None:
        raise ValueError(f"Invalid side for a Schwab order: {side!r}")
    if price:
        return template(ticker, qty, price)  # type: ignore[call-arg]
    return template(ticker, qty)  # type: ignore[call-arg]


async def schwabTrade(c, side, qty, ticker, price):
    """Execute a trade on Schwab.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
    """

    success_count = 0
    failure_count = 0

    try:
        accounts = await asyncio.to_thread(c.get_account_numbers)
        order_spec = _build_order(side, qty, ticker, price)

        for account in accounts.json():
            account_hash = account["hashValue"]
            try:
                order = await asyncio.to_thread(
                    c.place_order,
                    account_hash,
                    order_spec,
                )

                if order.status_code == 201:
                    print(
                        f"Order placed for {format_qty(qty)} shares of {ticker} on Schwab account {account['accountNumber']}"
                    )
                    success_count += 1
                else:
                    print(
                        f"Error placing order on Schwab account {account['accountNumber']}: {order.json()}"
                    )
                    failure_count += 1
            except Exception as e:
                print(
                    f"Error placing order for {ticker} on Schwab account {account['accountNumber']}: {str(e)}"
                )
                failure_count += 1
    except Exception as e:
        print(f"Error trading {ticker} on Schwab: {str(e)}")
        traceback.print_exc()
        return False

    return success_count > 0


async def schwabValidate(c, side, qty, ticker, price):
    """Validate order via Schwab preview.

    Returns:
        (True, ""): Order is valid
        (False, reason): Order would fail
    """

    try:
        accounts = await asyncio.to_thread(c.get_account_numbers)
        if accounts.status_code != 200:
            return (False, "Failed to get accounts")

        account_list = accounts.json()
        if not account_list:
            return (False, "No accounts found")

        account_hash = account_list[0]["hashValue"]
        order_spec = _build_order(side, qty, ticker, price)
        preview = await asyncio.to_thread(c.preview_order, account_hash, order_spec)

        if preview.status_code in (200, 201):
            return (True, "")

        try:
            error_data = preview.json()
            msg = error_data.get("message", error_data.get("error", f"HTTP {preview.status_code}"))
        except Exception:
            msg = f"HTTP {preview.status_code}"
        return (False, str(msg)[:100])
    except Exception as e:
        return (False, str(e).split("\n")[0][:100])


async def schwabGetHoldings(c, ticker=None):
    """Get holdings from Schwab."""

    accounts_response = await asyncio.to_thread(c.get_account_numbers)
    if accounts_response.status_code != 200:
        raise RuntimeError(f"Error getting Schwab accounts: {accounts_response.text}")

    accounts = accounts_response.json()
    holdings_data = {}

    for account in accounts:
        account_number = account["accountNumber"]
        account_hash = account["hashValue"]
        positions_response = await asyncio.to_thread(
            c.get_account, account_hash, fields=c.Account.Fields.POSITIONS
        )

        if positions_response.status_code != 200:
            raise RuntimeError(
                f"Schwab positions for account {account_number}: HTTP "
                f"{positions_response.status_code}: {positions_response.text[:200]}"
            )

        positions_data = positions_response.json()
        securities_account = positions_data.get("securitiesAccount", {})
        positions = securities_account.get("positions", [])

        # Handle case where positions is a dict (single position)
        if isinstance(positions, dict):
            positions = [positions]

        formatted_positions = []
        for position in positions:
            instrument = position.get("instrument", {})
            symbol = instrument.get("symbol")
            quantity = float(position.get("longQuantity", 0))
            average_price = float(position.get("averagePrice", 0))
            market_value = float(position.get("marketValue", 0))

            if not symbol:
                continue

            if ticker and symbol.upper() != ticker.upper():
                continue

            formatted_positions.append(
                {
                    "symbol": symbol,
                    "quantity": quantity,
                    "cost_basis": average_price * quantity,
                    "current_value": market_value,
                }
            )

        holdings_data[account_number] = formatted_positions

    return holdings_data


async def get_schwab_session():
    async def _initialize_schwab_client():
        return await asyncio.to_thread(
            auth.easy_client,
            os.getenv("SCHWAB_API_KEY"),
            os.getenv("SCHWAB_API_SECRET"),
            os.getenv("SCHWAB_CALLBACK_URL"),
            os.getenv("SCHWAB_TOKEN_PATH"),
            interactive=False,
        )

    client = await retry_operation(_initialize_schwab_client)
    print("✓ Schwab session initialized")
    return client
