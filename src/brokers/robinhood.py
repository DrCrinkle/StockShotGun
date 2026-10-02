"""Robinhood broker integration."""

import asyncio
import importlib
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pyotp
import robin_stocks.robinhood as rh
from brokers.base import retry_operation, rate_limiter, api_cache, normalize_qty

# Device-approval poll resilience. robin_stocks polls the push-approval
# endpoint in a bare `while True` and indexes the reply with no None check
# (robin_stocks/robinhood/authentication.py:56-59). A single HTTP 429 makes
# `request_get` return None, so `None["challenge_status"]` kills the whole
# login with "'NoneType' object is not subscriptable" -- even though the push
# was delivered and the operator approved it on their phone. Observed live
# 2026-09-03 after repeated logins tripped Robinhood's rate limiter.
_LOGIN_POLL_MAX_ATTEMPTS = 6
_LOGIN_POLL_BASE_DELAY = 2.0
_LOGIN_POLL_MAX_DELAY = 20.0

# Approval states that can never become "validated". robin_stocks' poll loop
# breaks only on "validated", so without this it spins on a dead challenge.
_TERMINAL_CHALLENGE_STATUSES = frozenset({"expired", "failed", "canceled", "cancelled"})

# Order-post rate limiting. robin_stocks' request_post catches its own
# "Received 429" exception, prints it, and returns None (orders.py:776), so a
# rate-limited order looks exactly like an accepted one to a caller that only
# checks for exceptions. Observed live 2026-10-02: a 47-order leftover sell
# printed "Sold" for orders Robinhood had refused with 429. A 429 means the
# order was never placed, so it is safe to retry; a timeout or 5xx is not
# (the order may exist), so only 429 is retried.
#
# Robinhood publishes no rate limit. The spacing below is a conservative
# guess; every 429 logs whatever rate-limit headers came back so the real
# limit can be set from evidence instead of guessed again.
_ORDER_POST_MIN_INTERVAL = 1.0
_ORDER_RETRY_ATTEMPTS = 4
_ORDER_RETRY_BASE_DELAY = 5.0
_ORDER_RETRY_MAX_DELAY = 60.0
_ORDER_REJECTED_STATES = frozenset({"rejected", "failed", "cancelled", "canceled"})

# Absolute, so the token cache does not follow the process working directory.
_TOKEN_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "tokens",
)


async def _get_robinhood_accounts() -> List[dict]:
    """Fetch and cache the user's Robinhood accounts."""
    cache_key = "robinhood_accounts"
    cached_accounts = api_cache.get(cache_key)
    if cached_accounts is not None:
        return cached_accounts

    accounts = await asyncio.to_thread(
        rh.account.load_account_profile,
        dataType="results",
    )
    api_cache.set(cache_key, accounts)
    return accounts


async def _get_symbol_for_instrument(instrument_url: str) -> str:
    """Convert an instrument URL to a symbol using a simple cache."""
    cache_key = f"robinhood_instrument_{instrument_url}"
    cached_symbol = api_cache.get(cache_key)
    if cached_symbol is not None:
        return cached_symbol

    symbol = await asyncio.to_thread(rh.get_symbol_by_url, instrument_url)
    api_cache.set(cache_key, symbol)
    return symbol


async def _get_latest_prices(symbols: List[str]) -> Dict[str, float]:
    """Fetch latest prices for a list of symbols in a single API call.

    Uses rh.get_quotes and keys each row by its own "symbol" field.
    rh.get_latest_price is deliberately avoided: it routes the request
    through an unordered set and strips rows for unquotable tickers, so
    positional zip against the requested order misassigns prices.
    """
    if not symbols:
        return {}

    quotes = await asyncio.to_thread(rh.get_quotes, symbols)
    price_map: Dict[str, float] = {}
    for quote in quotes or []:
        if not quote:
            continue  # unquotable instrument (e.g. delisted ticker)
        price = quote.get("last_extended_hours_trade_price") or quote.get("last_trade_price")
        try:
            price_map[quote["symbol"]] = float(price)
        except (KeyError, TypeError, ValueError):
            continue
    return price_map


async def _submit_order_for_account(
    account: dict,
    order_function,
    base_order_args: Dict[str, Any],
    side: str,
    ticker: str,
) -> bool:
    """Submit a single order for an account."""
    account_number = account["account_number"]
    brokerage_account_type = account["brokerage_account_type"]
    order_args = dict(base_order_args)
    order_args["account_number"] = account_number

    try:
        result = await asyncio.to_thread(order_function, **order_args)
        accepted, why = _order_accepted(result)
        if not accepted:
            print(
                f"Failed to {side} {ticker} on Robinhood account "
                f"{account_number}: {why}"
            )
            return False
        action_str = "Bought" if side == "buy" else "Sold"
        print(
            f"{action_str} {ticker} on Robinhood "
            f"{brokerage_account_type} account {account_number}"
        )
        return True
    except Exception as exc:
        print(f"Failed to {side} {ticker} on Robinhood account {account_number}: {exc}")
        return False


async def _collect_account_holdings(
    account: dict,
    ticker_filter: Optional[str],
) -> Tuple[str, Optional[List[dict]]]:
    """Retrieve and format holdings for a single account."""
    account_number = account["account_number"]
    positions = await asyncio.to_thread(
        rh.get_open_stock_positions,
        account_number=account_number,
    )

    if not positions:
        return account_number, None

    symbol_tasks = [
        asyncio.create_task(_get_symbol_for_instrument(position["instrument"]))
        for position in positions
    ]
    symbols = await asyncio.gather(*symbol_tasks)

    formatted_positions: List[dict] = []
    unique_symbols = set()

    for position, symbol in zip(positions, symbols):
        if not symbol:
            continue

        quantity = float(position["quantity"])
        if ticker_filter and symbol.upper() != ticker_filter.upper():
            continue

        cost_basis = float(position["average_buy_price"]) * quantity
        formatted_positions.append(
            {
                "symbol": symbol,
                "quantity": quantity,
                "cost_basis": cost_basis,
            }
        )
        unique_symbols.add(symbol)

    price_map = await _get_latest_prices(list(unique_symbols))
    for entry in formatted_positions:
        current_price = price_map.get(entry["symbol"], 0.0)
        entry["current_value"] = current_price * entry["quantity"]

    return account_number, formatted_positions


async def robinValidate(side, qty, ticker, price):
    """Validate order via Robinhood quote check.

    Returns:
        (True, ""): Ticker is valid and tradeable
        (False, reason): Ticker not found
        (None, ""): No credentials
    """
    await rate_limiter.wait_if_needed("Robinhood")

    from brokers.session_manager import session_manager

    session = await session_manager.get_session("Robinhood")
    if not session:
        return (None, "")

    try:
        prices = await asyncio.to_thread(rh.get_latest_price, ticker)
        if not prices or prices[0] is None:
            return (False, "Ticker not found or not tradeable")
        return (True, "")
    except Exception as e:
        return (False, str(e).split("\n")[0][:100])


async def robinTrade(side, qty, ticker, price, account_id=None):
    """Execute a trade on Robinhood.

    Args:
        account_id: when given (the engine's account-scoped dispatch path),
            place exactly ONE order for that account and return that single
            call's result. When None, fall back to the historical blind
            behaviour of fanning out over every account on the login.

            The `None` default is load-bearing: adding this parameter changes
            nothing until the spec's `multi_account` + `account_scoped_trade`
            flags flip, because `place_at_broker` only passes `account_id`
            for a spec that declares `account_scoped_trade=True`
            (`specs/account-scoped-brokers.md`, step 1 of 3).

    Returns:
        True: Trade executed successfully on at least one targeted account
        False: Trade failed on all targeted accounts
        None: No credentials (broker skipped)
    """
    await rate_limiter.wait_if_needed("Robinhood")

    from brokers.session_manager import session_manager

    session = await session_manager.get_session("Robinhood")
    if not session:
        print("No Robinhood credentials supplied, skipping")
        return None

    all_accounts = await _get_robinhood_accounts()

    if account_id is not None:
        # Account-scoped dispatch: exactly one order, no internal fan-out.
        # Without this narrowing, one leg per account against a blind fn
        # would place N accounts x N legs = N**2 live orders.
        all_accounts = [
            a for a in all_accounts if str(a.get("account_number")) == str(account_id)
        ]
        if not all_accounts:
            print(
                f"Robinhood account {account_id} not found on this login; "
                "refusing to place the order blind"
            )
            return False

    if side not in ["buy", "sell"]:
        print(f"Invalid side: {side}")
        return False

    if side == "buy":
        order_function = rh.order_buy_limit if price else rh.order_buy_market
    else:
        order_function = rh.order_sell_limit if price else rh.order_sell_market

    base_order_args = {
        "symbol": ticker,
        "quantity": normalize_qty(qty),
        "timeInForce": "gfd",
    }
    if price:
        base_order_args["limitPrice"] = price

    order_tasks = [
        asyncio.create_task(
            _submit_order_for_account(
                account,
                order_function,
                base_order_args,
                side,
                ticker,
            )
        )
        for account in all_accounts
    ]

    if not order_tasks:
        print("No Robinhood accounts available for trading")
        return False

    task_results = await asyncio.gather(*order_tasks, return_exceptions=True)
    success_count = sum(result is True for result in task_results)

    # Return True if at least one account succeeded
    return success_count > 0


async def robinGetHoldings(ticker=None):
    """Get holdings from Robinhood."""
    await rate_limiter.wait_if_needed("Robinhood")

    from brokers.session_manager import session_manager

    session = await session_manager.get_session("Robinhood")
    if not session:
        print("No Robinhood credentials supplied, skipping")
        return None

    holdings_data = {}
    all_accounts = await _get_robinhood_accounts()

    account_tasks = [
        asyncio.create_task(_collect_account_holdings(account, ticker))
        for account in all_accounts
    ]

    if not account_tasks:
        return holdings_data

    account_results = await asyncio.gather(*account_tasks, return_exceptions=True)
    for result in account_results:
        if isinstance(result, BaseException):
            print(f"Failed to load holdings for a Robinhood account: {result}")
            continue

        account_number, formatted_positions = result
        if formatted_positions is not None:
            holdings_data[account_number] = formatted_positions

    return holdings_data


def _order_accepted(result: Any) -> Tuple[bool, str]:
    """Did Robinhood accept the order? Only a reply carrying an order id in a
    non-rejected state counts. None (rate limited or a request error, which
    robin_stocks prints and swallows) and 4xx bodies (e.g. a 400 below the
    minimum order size) are failures, not "Sold"."""
    if result is None:
        return False, "no order response (rate limited or request error; see log above)"
    if not isinstance(result, dict):
        return False, f"unexpected order response: {str(result)[:200]}"
    if not result.get("id"):
        reason = result.get("detail") or result.get("non_field_errors") or result
        return False, f"order not accepted: {str(reason)[:200]}"
    state = str(result.get("state") or "").lower()
    if state in _ORDER_REJECTED_STATES:
        return False, f"order {state}: {result.get('reject_reason') or 'no reason given'}"
    return True, ""


def _retry_after_seconds(response: Any) -> Optional[float]:
    """Seconds from a Retry-After header, if it is a plain number."""
    raw = getattr(response, "headers", {}).get("Retry-After")
    try:
        return min(float(raw), _ORDER_RETRY_MAX_DELAY) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _rate_limit_headers(response: Any) -> Dict[str, str]:
    headers = getattr(response, "headers", {}) or {}
    return {
        k: v
        for k, v in headers.items()
        if k.lower() == "retry-after" or "ratelimit" in k.lower()
    }


def _install_order_post_guard() -> None:
    """Space order POSTs and retry the ones Robinhood rate-limits.

    Wraps the `request_post` name bound inside robin_stocks' orders module, so
    only order placement changes. Posts are serialized at least
    `_ORDER_POST_MIN_INTERVAL` apart (account legs run on parallel threads).
    A 429 is retried with backoff, honoring a numeric Retry-After; anything
    else is returned as-is. Idempotent.
    """
    orders = importlib.import_module("robin_stocks.robinhood.orders")
    if getattr(orders, "_ssg_order_guard", False):
        return

    original_request_post = orders.request_post
    lock = threading.Lock()
    last_post = [0.0]

    def guarded_request_post(
        url: str,
        payload: Any = None,
        timeout: int = 16,
        json: bool = False,
        jsonify_data: bool = True,
    ) -> Any:
        delay = _ORDER_RETRY_BASE_DELAY
        response = None
        for attempt in range(_ORDER_RETRY_ATTEMPTS):
            with lock:
                wait = last_post[0] + _ORDER_POST_MIN_INTERVAL - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last_post[0] = time.monotonic()
            # jsonify_data=False hands back the response even when robin_stocks
            # swallowed the 429, which is the only way to see the status.
            response = original_request_post(
                url, payload, timeout=timeout, json=json, jsonify_data=False
            )
            if response is None or response.status_code != 429:
                break
            if attempt == _ORDER_RETRY_ATTEMPTS - 1:
                print(
                    f"Robinhood order still rate-limited after "
                    f"{_ORDER_RETRY_ATTEMPTS} attempts; giving up "
                    f"(headers: {_rate_limit_headers(response)})"
                )
                break
            wait_for = _retry_after_seconds(response) or delay
            print(
                f"Robinhood order rate-limited (429, attempt {attempt + 1}/"
                f"{_ORDER_RETRY_ATTEMPTS}, headers: {_rate_limit_headers(response)}); "
                f"retrying in {wait_for:.0f}s"
            )
            time.sleep(wait_for)
            delay = min(delay * 2, _ORDER_RETRY_MAX_DELAY)

        if not jsonify_data:
            return response
        if response is None or response.status_code == 429:
            return None
        try:
            return response.json()
        except ValueError:
            return None

    orders.request_post = guarded_request_post  # type: ignore[attr-defined]
    orders._ssg_order_guard = True  # type: ignore[attr-defined]


def _install_login_poll_resilience() -> None:
    """Make the device-approval poll survive a rate-limited reply.

    Wraps the `request_get` name bound inside robin_stocks' authentication
    module so a None reply (429, or any non-JSON error) backs off and retries
    instead of propagating into a subscript. Scoped to that one module, so
    ordinary API calls keep their original behaviour. Idempotent.
    """
    auth = importlib.import_module("robin_stocks.robinhood.authentication")
    if getattr(auth, "_ssg_poll_resilience", False):
        return

    original_request_get = auth.request_get

    def resilient_request_get(*args: Any, **kwargs: Any) -> Any:
        delay = _LOGIN_POLL_BASE_DELAY
        for attempt in range(_LOGIN_POLL_MAX_ATTEMPTS):
            result = original_request_get(*args, **kwargs)
            if result is not None:
                # robin_stocks' approval loop (authentication.py:56-59) breaks
                # ONLY on "validated", so a terminal non-validated status makes
                # it poll a dead challenge forever. Observed live 2026-09-03:
                # Robinhood issued a challenge whose `expires_at` was already
                # ~90s in the past, so the first poll read "expired" and the
                # login hung until the caller's timeout killed it. Raise here
                # so the operator gets a reason instead of a silent stall.
                if isinstance(result, dict):
                    status = result.get("challenge_status")
                    if status in _TERMINAL_CHALLENGE_STATUSES:
                        raise RuntimeError(
                            f"Robinhood device-approval challenge is "
                            f"'{status}' -- it cannot be approved. Re-run to "
                            "issue a fresh challenge and approve it promptly; "
                            "the approval window can be under a minute."
                        )
                return result
            if attempt == _LOGIN_POLL_MAX_ATTEMPTS - 1:
                break
            print(
                f"Robinhood approval poll returned no body "
                f"(attempt {attempt + 1}/{_LOGIN_POLL_MAX_ATTEMPTS}); "
                f"retrying in {delay:.0f}s"
            )
            time.sleep(delay)
            delay = min(delay * 2, _LOGIN_POLL_MAX_DELAY)
        raise RuntimeError(
            "Robinhood device-approval poll never returned a body "
            f"after {_LOGIN_POLL_MAX_ATTEMPTS} attempts (rate limited). "
            "Wait for the limit to clear, then retry."
        )

    auth.request_get = resilient_request_get  # type: ignore[attr-defined]
    auth._ssg_poll_resilience = True  # type: ignore[attr-defined]


async def _assert_robinhood_logged_in() -> None:
    """Prove the session is authenticated, rather than trusting `rh.login`.

    `rh.login` reports a failed device-approval challenge by PRINTING
    "Login failed. Check credentials and try again." and returning normally.
    Without this check the session is cached as live and every later call
    fails with "load_account_profile can only be called when logged in",
    which reads as a broker outage instead of an auth failure. For the RSA
    sweep a silently-unauthenticated broker is worse: an empty holdings list
    is a state the sweep would act on.
    """
    profile = await asyncio.to_thread(rh.load_account_profile)
    if not profile:
        raise RuntimeError(
            "Robinhood login did not establish a session "
            "(device approval not completed)"
        )


async def get_robinhood_session(session_manager):
    """Get or create Robinhood session."""
    async with session_manager._get_session_lock("robinhood"):
        if "robinhood" not in session_manager._initialized:
            ROBINHOOD_USER = session_manager._get_env("ROBINHOOD_USER")
            ROBINHOOD_PASS = session_manager._get_env("ROBINHOOD_PASS")
            ROBINHOOD_MFA = session_manager._get_env("ROBINHOOD_MFA")

            if not (ROBINHOOD_USER and ROBINHOOD_PASS and ROBINHOOD_MFA):
                session_manager.sessions["robinhood"] = None
                session_manager._initialized.add("robinhood")
                return None

            _install_login_poll_resilience()
            _install_order_post_guard()

            async def _robinhood_login():
                mfa = pyotp.TOTP(ROBINHOOD_MFA).now()
                await asyncio.to_thread(
                    rh.login,
                    ROBINHOOD_USER,
                    ROBINHOOD_PASS,
                    mfa_code=mfa,
                    pickle_path=_TOKEN_DIR,
                )
                # `rh.login` swallows a failed challenge -- verify, don't trust.
                await _assert_robinhood_logged_in()
                return True

            try:
                # max_attempts=1: each retry sends a NEW device push and a new
                # poll, which is exactly what tripped Robinhood's rate limiter
                # (RETRY_ATTEMPTS=3 meant 3 pushes per session init).
                await retry_operation(_robinhood_login, max_attempts=1)
                # Step 2 of specs/account-scoped-brokers.md: publish the real
                # per-account ids so `session_manager_accounts` can discover one
                # leg per account instead of silently falling back to the
                # "primary" placeholder. This was the bare bool `True`, which
                # failed that helper's `isinstance(session, dict)` guard.
                # robin_stocks still holds the auth in module globals; this dict
                # is the account inventory, not the credential.
                _accounts = await _get_robinhood_accounts()
                _account_ids = [
                    str(a["account_number"])
                    for a in _accounts
                    if a.get("account_number")
                ]
                session_manager.sessions["robinhood"] = {
                    "authenticated": True,
                    "account_ids": _account_ids,
                }
                print(
                    f"\u2713 Robinhood session initialized "
                    f"({len(_account_ids)} account(s))"
                )
            except Exception as e:
                print(f"✗ Failed to initialize Robinhood session: {e}")
                session_manager.sessions["robinhood"] = None

            session_manager._initialized.add("robinhood")

        return session_manager.sessions.get("robinhood")
