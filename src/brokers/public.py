"""Public broker integration using official API.

Public charges $0.99 on a sell of reverse-split shares within 90 days of the
split when the sell is placed in its app or outside regular hours; API sells
in the regular session have not been charged. So a Public SELL is held to the
regular session (`_sell_session_refusal`), and every placed SELL reports what
Public's account history says it was charged (`_report_sell_fee`).
"""

import asyncio
import settings
import os
import json
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import market_hours
from brokers.base import broker_event, http_client, retry_operation, format_qty


TOKEN_CACHE_FILE = settings.TOKENS_DIR / "public_token.json"

# Token validity in minutes (24 hours)
TOKEN_VALIDITY_MINUTES = 1440
TOKEN_REFRESH_BUFFER_MINUTES = 5


def _load_cached_token():
    """Load cached access token if available and valid (not expired)."""
    if TOKEN_CACHE_FILE.exists():
        try:
            with open(TOKEN_CACHE_FILE, "r") as f:
                data = json.load(f)
                access_token = data.get("access_token")
                expires_at = data.get("expires_at")

                if access_token and expires_at:
                    current_time = time.time()
                    if current_time < (
                        expires_at - (TOKEN_REFRESH_BUFFER_MINUTES * 60)
                    ):
                        return access_token
                    return None
                elif access_token:
                    # Legacy token without expiration - treat as invalid
                    return None
        except Exception:
            return None
    return None


def _save_token(access_token):
    """Save access token to cache file with expiration timestamp."""
    TOKEN_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        expires_at = time.time() + (TOKEN_VALIDITY_MINUTES * 60)

        with open(TOKEN_CACHE_FILE, "w") as f:
            json.dump({"access_token": access_token, "expires_at": expires_at}, f)
    except Exception as e:
        print(f"Warning: Failed to cache Public access token: {e}")


async def _generate_access_token(api_secret):
    """Generate a new access token from API secret."""
    url = "https://api.public.com/userapiauthservice/personal/access-tokens"
    payload = {"validityInMinutes": TOKEN_VALIDITY_MINUTES, "secret": api_secret}

    async def _fetch_token():
        """Fetch token with retry support."""
        response = await http_client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
        access_token = data.get("accessToken")

        if not access_token:
            raise RuntimeError("No access token in response")

        return access_token

    try:
        access_token = await retry_operation(_fetch_token)
        _save_token(access_token)
        return access_token
    except Exception as e:
        print(f"Error generating Public access token: {str(e)}")
        return None


async def _refresh_token_if_needed(session):
    """Refresh the Public access token if it's expired or about to expire."""
    PUBLIC_API_SECRET = os.getenv("PUBLIC_API_SECRET")
    if not PUBLIC_API_SECRET:
        return None

    cached_token = _load_cached_token()
    if not cached_token:
        new_token = await _generate_access_token(PUBLIC_API_SECRET)
        if new_token:
            session["access_token"] = new_token
            return new_token
        return None

    return cached_token


async def _fresh_token(session):
    """Mint a new access token after Public refused one, store it in the
    session and the cache, and return it (None when minting failed).

    It bypasses the token file on purpose: by our own clock the cached token
    is still valid, and it is the one Public just refused.
    """
    token = await _generate_access_token(os.getenv("PUBLIC_API_SECRET"))
    if token:
        session["access_token"] = token
    return token


class _TokenRefused(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Public refused the access token (HTTP 401)")


async def _get_accounts(access_token):
    """Every account id on the login. Raises `_TokenRefused` on a 401 and
    any other failure as itself."""
    url = "https://api.public.com/userapigateway/trading/account"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    response = await http_client.get(url, headers=headers)
    if response.status_code == 401:
        raise _TokenRefused()
    response.raise_for_status()
    accounts = response.json().get("accounts", [])
    return [acc.get("accountId") for acc in accounts if acc.get("accountId")]


def _error_reason(response) -> str:
    """Public's own explanation for a rejected request, from the body."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:300] or "no response body"
    if isinstance(body, dict):
        for key in ("message", "error", "detail", "errorMessage", "reason"):
            if body.get(key):
                return str(body[key])[:300]
    return str(body)[:300]


def _sell_session_refusal(side) -> str | None:
    """Why a Public order must not be sent now, or None. Only a SELL is held:
    the $0.99 reverse-split fee is charged on sells outside regular hours."""
    if side.lower() != "sell":
        return None
    now = market_hours.utc_now()
    if market_hours.is_regular_session(now):
        return None
    eastern = now.astimezone(market_hours.EASTERN)
    return (
        "Public SELL held: outside regular US market hours "
        f"(now {eastern:%a %Y-%m-%d %H:%M} ET; the session is 09:30-16:00 ET on "
        "trading days). Public charges $0.99 on reverse-split sells outside it; "
        "send it again in the regular session."
    )


async def publicValidate(session, side, qty, ticker, price):
    """Pre-flight: the regular-session hold on sells, so a held sell shows as
    a pre-flight skip (and an automate sell trigger stays owed at Public)."""
    refusal = _sell_session_refusal(side)
    return (False, refusal) if refusal else (True, "")


# How long a placed SELL is followed to read its fee. Past these, the fee is
# reported as not yet readable; the sell itself is unaffected.
FEE_ORDER_WAIT_SECONDS = 20.0
FEE_HISTORY_WAIT_SECONDS = 30.0
FEE_POLL_INTERVAL_SECONDS = 2.0

# Every Public sell carries a one-cent regulatory fee (SEC fee and FINRA TAF,
# rounded up); a charge above it is the one worth stopping for.
ROUTINE_SELL_FEE = Decimal("0.01")

_ENDED_STATUSES = {"FILLED", "CANCELLED", "QUEUED_CANCELLED", "REJECTED", "EXPIRED", "REPLACED"}


def _decimal(value) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"unreadable amount {value!r}") from None


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class _FeeUnreadable(Exception):
    pass


async def _poll_order(headers, account_id, order_id) -> dict:
    """The order once it has ended; `_FeeUnreadable` if it has not by the
    deadline (a 404 right after placing is Public not having it yet)."""
    url = f"https://api.public.com/userapigateway/trading/{account_id}/order/{order_id}"
    deadline = time.monotonic() + FEE_ORDER_WAIT_SECONDS
    status = "not found"
    while True:
        response = await http_client.get(url, headers=headers)
        if response.status_code == 200:
            order = response.json()
            status = order.get("status") or "no status"
            if status in _ENDED_STATUSES:
                return order
        elif response.status_code != 404:
            raise _FeeUnreadable(
                f"order status read failed: HTTP {response.status_code}: {_error_reason(response)}"
            )
        if time.monotonic() >= deadline:
            raise _FeeUnreadable(
                f"order not filled after {FEE_ORDER_WAIT_SECONDS:.0f}s (status {status})"
            )
        await asyncio.sleep(FEE_POLL_INTERVAL_SECONDS)


def _sell_rows(rows, ticker, since: datetime):
    """History rows since a sell of `ticker` was placed at `since`: its SELL
    TRADE rows; non-trade rows for the ticker that take cash out or say 'fee'
    (where a separately posted reverse-split fee would land); and non-trade
    cash debits naming no symbol, which cannot be tied to the sell but are
    not dismissed either."""
    trades, charges, unattributed = [], [], []
    for row in rows:
        stamp = row.get("timestamp")
        if not stamp or _timestamp(stamp) < since:
            continue
        symbol = (row.get("symbol") or "").upper()
        if row.get("type") == "TRADE":
            if symbol == ticker.upper() and row.get("side") == "SELL":
                trades.append(row)
            continue
        debit = _decimal(row.get("netAmount")) < 0
        if symbol == ticker.upper():
            if debit or "fee" in (row.get("description") or "").lower():
                charges.append(row)
        elif not symbol and debit:
            unattributed.append(row)
    return trades, charges, unattributed


async def _sell_charges(headers, account_id, ticker, order) -> tuple[Decimal, list[str], bool]:
    """What Public's history says one ended sell was charged, and how it is
    made up. Rows carry no order id, so a sell is matched by account, ticker,
    side and time; rows whose quantity is not the order's filled quantity
    make it unattributable. The flag is set when a debit in the window names
    no symbol: not counted in the total, but not to be read as routine."""
    filled = _decimal(order.get("filledQuantity"))
    if filled == 0:
        return Decimal("0"), [f"order {order.get('status')} with nothing filled"], False
    since = _timestamp(order["createdAt"]) - timedelta(seconds=5)
    url = f"https://api.public.com/userapigateway/trading/{account_id}/history"
    params = {"start": since.isoformat(), "pageSize": 100}
    deadline = time.monotonic() + FEE_HISTORY_WAIT_SECONDS
    while True:
        response = await http_client.get(url, headers=headers, params=params)
        if response.status_code != 200:
            raise _FeeUnreadable(
                f"history read failed: HTTP {response.status_code}: {_error_reason(response)}"
            )
        trades, charges, unattributed = _sell_rows(response.json().get("transactions") or [], ticker, since)
        sold = sum((-_decimal(t.get("quantity")) for t in trades), Decimal("0"))
        if sold > filled:
            raise _FeeUnreadable(
                f"{len(trades)} {ticker} sell rows ({sold} shares) since the order, "
                f"more than its {filled} filled; cannot tell which are this order's"
            )
        if sold == filled:
            break
        if time.monotonic() >= deadline:
            raise _FeeUnreadable(
                f"fill not posted to account history after {FEE_HISTORY_WAIT_SECONDS:.0f}s "
                f"({sold} of {filled} shares posted)"
            )
        await asyncio.sleep(FEE_POLL_INTERVAL_SECONDS)

    fees = Decimal("0")
    unnamed = Decimal("0")
    for trade in trades:
        row_fees = _decimal(trade.get("fees"))
        fees += row_fees
        # Public's net is the principal less the fees, rounded to the cent. A
        # larger gap is a charge the fees field does not name.
        if trade.get("principalAmount") in (None, "") or trade.get("netAmount") in (None, ""):
            continue
        withheld = _decimal(trade.get("principalAmount")) - _decimal(trade.get("netAmount"))
        gap = withheld.quantize(Decimal("0.01")) - row_fees
        if gap > Decimal("0.01"):
            unnamed += gap
    parts = [f"fees ${fees}"]
    if unnamed:
        parts.append(f"${unnamed} more withheld from the proceeds than the fees field shows")
    separate = sum((-_decimal(c.get("netAmount")) for c in charges), Decimal("0"))
    for charge in charges:
        parts.append(f"separate row {charge.get('description')!r} {charge.get('netAmount')}")
    for debit in unattributed:
        parts.append(
            f"unattributed debit {debit.get('description')!r} {debit.get('netAmount')} "
            "naming no symbol, in the same window"
        )
    return fees + unnamed + max(separate, Decimal("0")), parts, bool(unattributed)


async def _report_sell_fee(headers, account_id, order_id, ticker) -> None:
    """Say what a placed SELL was charged. Never raises: the order is placed,
    and a failure here must not read as a failed sell."""
    where = f"SELL {ticker} on Public account {account_id} (order {order_id})"
    try:
        order = await _poll_order(headers, account_id, order_id)
        total, parts, unattributed = await _sell_charges(headers, account_id, ticker, order)
    except Exception as exc:  # noqa: BLE001 — any failure means "unknown"
        reason = str(exc) if isinstance(exc, _FeeUnreadable) else f"{type(exc).__name__}: {exc}"
        broker_event(
            f"⚠ Public fee UNKNOWN for {where}: {reason}. This is not 'no fee'; "
            "check the trade confirmation.",
            level="warning",
        )
        return
    detail = "; ".join(parts)
    if unattributed and total <= ROUTINE_SELL_FEE:
        broker_event(
            f"⚠ Public fee UNCERTAIN for {where}: ${total} on the sell itself, but "
            f"account history shows a debit it cannot tie to the sell ({detail}); "
            "check the trade confirmation.",
            level="warning",
        )
    elif total > ROUTINE_SELL_FEE:
        broker_event(
            f"⚠⚠ PUBLIC FEE CHARGED: ${total} on {where} ({detail}), above the routine "
            f"${ROUTINE_SELL_FEE} regulatory fee; likely Public's $0.99 reverse-split "
            "selling fee.",
            level="warning",
        )
    else:
        broker_event(f"Public fee for {where}: ${total} per account history ({detail})")


async def publicTrade(session, side, qty, ticker, price):
    """Execute a trade on Public across all accounts.

    A SELL outside the regular session is not sent (False). Each placed SELL
    then has its fee read back from account history and reported.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
    """
    refusal = _sell_session_refusal(side)
    if refusal:
        broker_event(f"⚠ {refusal}", level="warning")
        return False

    access_token = await _refresh_token_if_needed(session)
    if not access_token:
        print("Failed to refresh Public access token")
        return False

    session["access_token"] = access_token
    account_ids = session["account_ids"]

    if not account_ids:
        print("No Public accounts found")
        return False

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    order_type = "MARKET" if price is None else "LIMIT"
    order_side = "BUY" if side.lower() == "buy" else "SELL"

    success_count = 0
    placed_sells: list[tuple[dict, str, str]] = []

    for account_id in account_ids:
        # Generate unique orderId for each account to avoid deduplication conflicts
        order_id = str(uuid.uuid4())
        print(f"Generated orderId for account {account_id}: {order_id}")

        payload = {
            "orderId": order_id,
            "instrument": {"symbol": ticker, "type": "EQUITY"},
            "orderSide": order_side,
            "orderType": order_type,
            "expiration": {"timeInForce": "DAY"},
        }

        if isinstance(qty, (int, float)) and qty > 0:
            payload["quantity"] = format_qty(qty)
        else:
            print(f"Invalid quantity for {ticker}: {qty}")
            continue

        if price is not None:
            payload["limitPrice"] = str(price)
        try:
            url = f"https://api.public.com/userapigateway/trading/{account_id}/order"
            response = await http_client.post(url, headers=headers, json=payload)

            if response.status_code == 401:
                # Refused at auth, so nothing was placed: one resend is safe.
                print(f"Token refused, minting a new one and resending the {ticker} order once...")
                new_token = await _fresh_token(session)
                if new_token:
                    headers["Authorization"] = f"Bearer {new_token}"
                    response = await http_client.post(
                        url, headers=headers, json=payload
                    )
                else:
                    print(f"Failed to refresh token for {ticker} order")
                    continue

            if response.status_code >= 400:
                # raise_for_status() alone reports only "400 Bad Request";
                # Public's reason (OTC restriction, below minimum, ...) is in
                # the body, and it is the only actionable part.
                print(
                    f"Failed to place order for {ticker} on Public account "
                    f"{account_id}: HTTP {response.status_code}: "
                    f"{_error_reason(response)}"
                )
                continue

            action_str = "Bought" if side.lower() == "buy" else "Sold"
            print(f"{action_str} {ticker} on Public account {account_id}")
            success_count += 1
            if order_side == "SELL":
                placed_sells.append((dict(headers), account_id, order_id))
        except Exception as e:
            print(
                f"Failed to place order for {ticker} on Public account {account_id}: {str(e)}"
            )

    # Every account's order is sent before any fee is read, so following one
    # fill never delays another account's sell.
    await asyncio.gather(
        *(_report_sell_fee(h, account_id, order_id, ticker) for h, account_id, order_id in placed_sells)
    )
    return success_count > 0


async def publicGetHoldings(session, ticker=None):
    """Get holdings from Public across all accounts."""

    access_token = await _refresh_token_if_needed(session)
    if not access_token:
        raise RuntimeError("Failed to refresh Public access token")

    session["access_token"] = access_token
    account_ids = session["account_ids"]

    if not account_ids:
        raise RuntimeError("No Public accounts found")

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    holdings_data = {}

    try:
        for account_id in account_ids:
            url = f"https://api.public.com/userapigateway/trading/{account_id}/portfolio/v2"
            response = await http_client.get(url, headers=headers)

            if response.status_code == 401:
                print("Token refused, minting a new one and reading holdings again...")
                new_token = await _fresh_token(session)
                if new_token:
                    headers["Authorization"] = f"Bearer {new_token}"
                    response = await http_client.get(url, headers=headers)
                else:
                    raise RuntimeError(
                        f"Public token refresh failed reading account {account_id}"
                    )

            response.raise_for_status()
            data = response.json()

            positions = data.get("positions", [])
            formatted_positions = []

            for position in positions:
                instrument = position.get("instrument", {})
                symbol = instrument.get("symbol", "")

                if ticker and symbol.upper() != ticker.upper():
                    continue

                quantity = float(position.get("quantity", 0) or 0)
                current_value = float(position.get("currentValue", 0) or 0)

                # Cost basis is a nested dict with totalCost field
                cost_basis_data = position.get("costBasis", {})
                cost_basis = (
                    float(cost_basis_data.get("totalCost", 0) or 0)
                    if isinstance(cost_basis_data, dict)
                    else 0
                )

                formatted_positions.append(
                    {
                        "symbol": symbol,
                        "quantity": quantity,
                        "cost_basis": cost_basis,
                        "current_value": current_value,
                    }
                )

            holdings_data[account_id] = formatted_positions

        return holdings_data

    except Exception as e:
        raise RuntimeError(f"Error getting Public holdings: {e}") from e


async def get_public_session():
    session = {
        "access_token": _load_cached_token()
        or await _generate_access_token(os.getenv("PUBLIC_API_SECRET"))
    }
    if not session["access_token"]:
        raise RuntimeError("Failed to obtain a Public access token")

    try:
        account_ids = await _get_accounts(session["access_token"])
    except _TokenRefused:
        if not await _fresh_token(session):
            raise RuntimeError(
                "Public refused the cached token and a new one could not be minted"
            )
        account_ids = await _get_accounts(session["access_token"])
    if not account_ids:
        print("⚠️  Public authenticated but no accounts found")

    print(f"✓ Public session initialized ({len(account_ids)} account(s) found)")
    session["account_ids"] = account_ids
    return session
