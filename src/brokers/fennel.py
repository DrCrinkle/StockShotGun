"""Fennel broker integration using official REST API."""

import os
import traceback
from brokers.base import http_client, retry_operation, format_qty


API_BASE = "https://api.fennel.com"


async def _fennel_submit_order(access_token, account_id, side, qty, ticker, price):
    """POST one order to `/order/create` for exactly ONE Fennel account_id.

    Shared by the account-scoped path and the fan-out loop in `fennelTrade`.
    Never raises; returns True/False so callers can tally success.
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # side: 1=BUY, 2=SELL
    # order_type: 1=MARKET, 2=LIMIT
    side_enum = 1 if side.lower() == "buy" else 2
    order_type = 1 if not price else 2

    order_data = {
        "account_id": account_id,
        "symbol": ticker.upper(),
        "shares": qty,
        "limit_price": float(price) if price else 0,
        "side": side_enum,
        "type": order_type,
        "time_in_force": 1,  # DAY
        "route": "EXCHANGE_ATS_SDP",
    }

    try:
        response = await http_client.post(
            f"{API_BASE}/order/create",
            headers=headers,
            json=order_data,
            timeout=30.0,
        )

        if response.status_code == 200:
            action_str = "Bought" if side.lower() == "buy" else "Sold"
            order_type_str = "market" if not price else f"limit @ ${price}"
            print(
                f"{action_str} {format_qty(qty)} shares of {ticker} on Fennel account {account_id} ({order_type_str})"
            )
            return True
        else:
            error_msg = response.text or "Unknown error"
            print(
                f"Failed to place order for {ticker} on Fennel account {account_id}: {error_msg}"
            )
            return False

    except Exception as e:
        print(
            f"Error placing order for {ticker} on Fennel account {account_id}: {str(e)}"
        )
        traceback.print_exc()
        return False


async def fennelTrade(fennel_session, side, qty, ticker, price, account_id=None):
    """Execute a trade on Fennel using official API.

    Args:
        account_id: when given (the engine's account-scoped dispatch, see
            `BrokerSpec.account_scoped_trade`), places exactly ONE order for
            that account. When omitted, fans out over every account_id cached
            in the session.

    Returns:
        True: the order was placed (on the given account, or on at least one
            account in the fan-out)
        False: the order failed (on the given account, or on every account in
            the fan-out)
    """

    access_token = fennel_session["access_token"]

    if account_id is not None:
        return await _fennel_submit_order(
            access_token, account_id, side, qty, ticker, price
        )

    account_ids = fennel_session["account_ids"]

    success_count = 0
    failure_count = 0

    for aid in account_ids:
        ok = await _fennel_submit_order(access_token, aid, side, qty, ticker, price)
        if ok:
            success_count += 1
        else:
            failure_count += 1

    return success_count > 0


async def fennelGetHoldings(fennel_session, ticker=None):
    """Get holdings from Fennel using official API."""

    access_token = fennel_session["access_token"]
    account_ids = fennel_session["account_ids"]

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    try:
        holdings_data = {}

        for account_id in account_ids:
            response = await http_client.post(
                f"{API_BASE}/portfolio/positions",
                headers=headers,
                json={"account_id": account_id},
                timeout=30.0,
            )

            if response.status_code != 200:
                print(
                    f"Failed to get holdings for Fennel account {account_id}: {response.text}"
                )
                continue

            response_data = response.json()
            positions = response_data.get("positions", [])
            formatted_positions = []

            for position in positions:
                symbol = position.get("symbol", "")
                quantity = float(position.get("shares", 0))
                market_value = float(position.get("value", 0))

                # Cost basis is not directly provided in positions endpoint
                # Using market_value as an approximation
                cost_basis = market_value

                if ticker and symbol.upper() != ticker.upper():
                    continue

                formatted_positions.append(
                    {
                        "symbol": symbol,
                        "quantity": quantity,
                        "cost_basis": cost_basis,
                        "current_value": market_value,
                    }
                )

            holdings_data[account_id] = formatted_positions

        return holdings_data

    except Exception as e:
        raise RuntimeError(f"Error getting Fennel holdings: {e}") from e


async def get_fennel_session():
    access_token = os.getenv("FENNEL_ACCESS_TOKEN")

    async def _fetch_fennel_accounts():
        response = await http_client.get(
            f"{API_BASE}/accounts/info",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        if response.status_code != 200:
            raise Exception(f"Failed to fetch accounts: {response.text or 'Unknown error'}")
        return [account["id"] for account in response.json().get("accounts", [])]

    account_ids = await retry_operation(_fetch_fennel_accounts)
    print(f"✓ Fennel session initialized ({len(account_ids)} account(s))")
    return {"access_token": access_token, "account_ids": account_ids}
