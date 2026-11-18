"""Tradier broker integration."""

import os
from .base import http_client, api_cache, retry_operation, normalize_qty


async def tradierTrade(session, side, qty, ticker, price):
    """Execute a trade on Tradier.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
    """

    token = session.get("token")
    account_ids = session.get("account_ids", [])

    if not account_ids:
        print("No Tradier accounts found.")
        return False

    success_count = 0
    failure_count = 0

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    order_type = "limit" if price else "market"
    price_data = {"price": f"{price}"} if price else {}

    for account_id in account_ids:
        try:
            response = await http_client.post(
                f"https://api.tradier.com/v1/accounts/{account_id}/orders",
                data={
                    "class": "equity",
                    "symbol": ticker,
                    "side": side,
                    "quantity": normalize_qty(qty),
                    "type": order_type,
                    "duration": "day",
                    **price_data,
                },
                headers=headers,
            )

            if response.status_code != 200:
                print(f"Error placing order on account {account_id}: {response.text}")
                failure_count += 1
            else:
                action_str = "Bought" if side == "buy" else "Sold"
                print(f"{action_str} {ticker} on Tradier account {account_id}")
                success_count += 1
        except Exception as e:
            print(
                f"Error placing order for {ticker} on Tradier account {account_id}: {str(e)}"
            )
            failure_count += 1

    return success_count > 0


async def tradierValidate(session, side, qty, ticker, price):
    """Validate order via Tradier quote check.

    Returns:
        (True, ""): Ticker is valid and tradeable
        (False, reason): Ticker not found
    """

    try:
        token = session.get("token")
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        response = await http_client.get(
            "https://api.tradier.com/v1/markets/quotes",
            params={"symbols": ticker},
            headers=headers,
        )
        if response.status_code != 200:
            return (False, f"Quote lookup failed (HTTP {response.status_code})")

        data = response.json()
        if not isinstance(data, dict):
            return (False, "Invalid quote response")

        # Tradier returns unmatched_symbols for unknown tickers
        unmatched = data.get("quotes", {}).get("unmatched_symbols")
        if unmatched:
            return (False, "Ticker not found")

        quote = data.get("quotes", {}).get("quote")
        if not quote:
            return (False, "Ticker not found")

        return (True, "")
    except Exception as e:
        return (False, str(e).split("\n")[0][:100])


async def tradierGetHoldings(session, ticker=None):
    """Get holdings from Tradier."""

    token = session.get("token")
    account_ids = session.get("account_ids", [])

    if not account_ids:
        raise RuntimeError("No Tradier accounts found.")

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    holdings_data = {}

    for account_id in account_ids:
        response = await http_client.get(
            f"https://api.tradier.com/v1/accounts/{account_id}/positions",
            headers=headers,
        )

        if response.status_code != 200:
            raise RuntimeError(
                f"Tradier positions for account {account_id}: HTTP "
                f"{response.status_code}: {response.text[:200]}"
            )
        try:
            data = response.json()
        except ValueError as e:
            raise RuntimeError(
                f"Tradier positions for account {account_id} are not JSON: {response.text[:200]}"
            ) from e
        if not isinstance(data, dict):
            raise RuntimeError(
                f"Tradier positions for account {account_id} have an unexpected shape: {str(data)[:200]}"
            )
        # An account with no positions comes back as {"positions": "null"}.
        wrapper = data.get("positions")
        positions = wrapper.get("position", []) if isinstance(wrapper, dict) else []

        if not positions:
            holdings_data[account_id] = []
            continue

        # Handle case where only one position is returned (comes as dict instead of list)
        if isinstance(positions, dict):
            positions = [positions]

        if ticker:
            positions = [pos for pos in positions if pos.get("symbol") == ticker]

        symbols = [s for pos in positions if isinstance(s := pos.get("symbol"), str)]
        if symbols:
            quotes_response = await http_client.get(
                "https://api.tradier.com/v1/markets/quotes",
                params={"symbols": ",".join(symbols)},
                headers=headers,
            )
            # Parse JSON response - guard against non-dict responses
            try:
                quotes_data = quotes_response.json()
                if not isinstance(quotes_data, dict):
                    print(
                        f"Unexpected quotes response format from Tradier: {quotes_data}"
                    )
                    quotes = []
                else:
                    quotes = quotes_data.get("quotes", {}).get("quote", [])
                    if not isinstance(quotes, list):
                        quotes = [quotes] if quotes else []
            except (ValueError, AttributeError) as e:
                print(
                    f"Error parsing Tradier quotes response: {e}. Response: {quotes_response.text[:200]}"
                )
                quotes = []
            quotes_dict = {quote.get("symbol"): quote.get("last") for quote in quotes}
        else:
            quotes_dict = {}

        holdings_data[account_id] = [
            {
                "symbol": pos.get("symbol"),
                "quantity": pos.get("quantity"),
                "cost_basis": pos.get("cost_basis"),
                "current_value": float(pos.get("quantity", 0))
                * quotes_dict.get(pos.get("symbol"), 0),
            }
            for pos in positions
        ]

    return holdings_data


async def get_tradier_session():
    """Fetch the account ids for the access token (cached per token)."""
    token = os.getenv("TRADIER_ACCESS_TOKEN")
    cache_key = f"tradier_profile_{token[:10]}"
    cached_profile = api_cache.get(cache_key)
    if cached_profile:
        count = len(cached_profile.get("account_ids", []))
        print(f"✓ Tradier credentials available ({count} account{'s' if count != 1 else ''}) [cached]")
        return cached_profile

    async def _fetch_tradier_profile():
        response = await http_client.get(
            "https://api.tradier.com/v1/user/profile",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        if response.status_code != 200:
            raise Exception(f"Failed to fetch profile: HTTP {response.status_code}")
        profile_data = response.json()
        if not isinstance(profile_data, dict):
            raise Exception(f"Unexpected profile response format: {profile_data}")
        accounts = profile_data.get("profile", {}).get("account", [])
        return {
            "token": token,
            "account_ids": [account["account_number"] for account in accounts] if accounts else [],
        }

    session_data = await retry_operation(_fetch_tradier_profile)
    api_cache.set(cache_key, session_data)
    count = len(session_data.get("account_ids", []))
    print(f"✓ Tradier credentials available ({count} account{'s' if count != 1 else ''})")
    return session_data
