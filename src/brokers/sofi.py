"""SoFi broker integration."""

import json
import os
import asyncio
import pyotp
import traceback
from .browser_utils import (
    create_browser,
    fill_field,
    trusted_click,
    stop_browser,
    get_page_url,
    wait_for_ready_state,
)
from curl_cffi import requests as curl_requests
from .base import rate_limiter


def _build_sofi_headers(csrf_token=None):
    """Build headers for SoFi API requests."""
    headers = {
        "accept": "application/json",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/json",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
        "x-requested-with": "XMLHttpRequest",
    }
    if csrf_token:
        headers["csrf-token"] = csrf_token
        headers["origin"] = "https://www.sofi.com"
        headers["referer"] = "https://www.sofi.com/"
        headers["sec-fetch-site"] = "same-origin"
        headers["sec-fetch-mode"] = "cors"
        headers["sec-fetch-dest"] = "empty"
    return headers


def _parse_js_cookies(cookie_string):
    """Parse document.cookie string into a dict."""
    cookies = {}
    if not cookie_string:
        return cookies
    for pair in cookie_string.split(";"):
        pair = pair.strip()
        if "=" in pair:
            eq_idx = pair.index("=")
            name = pair[:eq_idx].strip()
            value = pair[eq_idx + 1:].strip()
            if name:
                cookies[name] = value
    return cookies


class _CookieCollector:
    """Collects cookies from Set-Cookie response headers via CDP events.

    Chrome throttles all CDP cookie-read calls (storage.getCookies,
    network.getCookies, network.getAllCookies) when the browser isn't
    focused, making post-login extraction impossible. Instead we capture
    Set-Cookie headers in real-time as responses arrive during login.
    """

    def __init__(self):
        self.cookies: dict[str, str] = {}

    def handle_response_extra_info(self, event):
        """CDP ResponseReceivedExtraInfo handler — parses Set-Cookie headers."""
        if not hasattr(event, "headers"):
            return
        headers = event.headers
        if not headers:
            return
        raw = headers.get("set-cookie") or headers.get("Set-Cookie") or ""
        if not raw:
            return
        for line in raw.split("\n"):
            line = line.strip()
            if not line or "=" not in line:
                continue
            cookie_part = line.split(";")[0]
            eq_idx = cookie_part.index("=")
            name = cookie_part[:eq_idx].strip()
            value = cookie_part[eq_idx + 1:].strip()
            if name:
                self.cookies[name] = value


async def _merge_cookies(page, collector):
    """Merge header-intercepted cookies with JS document.cookie.

    Header cookies take precedence since they include httpOnly cookies.
    """
    js_cookies = await page.evaluate("document.cookie")
    js_parsed = _parse_js_cookies(js_cookies)
    return {**js_parsed, **collector.cookies}


# Only visible nodes are real errors; Auth0's universal login ships every error
# string as a hidden template (they still contain "#{errorCode}" placeholders), so
# querying without the visibility filter reports failures that never occurred.
_VISIBLE_ERRORS_JS = """JSON.stringify(
  Array.from(document.querySelectorAll('[role=alert],[class*=error],[id*=error]'))
    .filter(e => e.offsetParent !== null && (e.innerText || '').trim())
    .map(e => (e.innerText || '').trim())
    .filter(t => !t.includes('#{'))
    .slice(0, 3)
)"""


async def _collect_all_cookies(browser, page, collector):
    """Full cookie jar, including httpOnly cookies.

    ``_merge_cookies`` only sees ``document.cookie`` (httpOnly excluded) plus
    Set-Cookie headers observed during THIS run. On the cookie-reuse fast path no
    login happens, so no Set-Cookie headers arrive and the auth cookies
    (SOFI_SESSION and friends are httpOnly) are simply absent — the jar looks
    populated but every API call 401s. Reading the browser's own store via CDP
    fixes that; the header collector stays as a fallback and for anything the
    CDP read misses.
    """
    jar = {}
    try:
        for c in await browser.cookies.get_all():
            name = getattr(c, "name", None)
            if name:
                jar[name] = getattr(c, "value", "")
    except Exception as exc:
        print(f"Warning: CDP cookie read failed ({exc}); falling back to document.cookie")

    merged = await _merge_cookies(page, collector)
    # CDP values win: they include httpOnly, which document.cookie cannot see.
    return {**merged, **jar}


async def _await_authenticated(page, timeout=30):
    """Poll until the browser is off the Auth0 login host and inside the app.

    A fresh login lands on ``https://www.sofi.com/wealth/app`` and only then
    client-side routes to ``/overview``, so requiring "overview" in the URL
    rejects a login that actually succeeded (observed 2026-08-28: verified
    login reported as "unexpected page: .../wealth/app"). Being off
    ``login.sofi.com`` while inside ``/wealth/app`` is the reliable signal.
    """
    for _ in range(timeout * 2):
        url = await get_page_url(page) or ""
        if url and "login.sofi.com" not in url and "/wealth/app" in url:
            return True
        await asyncio.sleep(0.5)
    return False


async def _describe_login_failure(page):
    """Best-effort human-readable reason a SoFi login did not reach the overview.

    Falls back to the current URL when the page exposes no visible error, so the
    caller always logs something more actionable than a downstream 401.
    """
    try:
        raw = await page.evaluate(_VISIBLE_ERRORS_JS)
        errors = json.loads(raw) if raw else []
    except Exception:
        errors = []

    if errors:
        return "; ".join(errors)

    url = await get_page_url(page)
    if url and "login" in url:
        return "still on the login page (credentials rejected or challenge blocked)"
    return f"unexpected page: {url}"


async def _sofi_authenticate(session_info):
    """Authenticate with SoFi using browser automation and return cookies.

    Cookies are captured in real-time from Set-Cookie response headers via CDP
    network events, avoiding post-login CDP cookie extraction calls that Chrome
    throttles when the browser window isn't focused.
    """
    import zendriver.cdp.network as cdp_network

    username = session_info["username"]
    password = session_info["password"]
    totp_secret = session_info.get("totp_secret")

    browser = None
    collector = _CookieCollector()

    try:
        headless = os.getenv("HEADLESS", "true").lower() == "true"
        browser = await create_browser(headless=headless)

        # Try to load existing cookies
        try:
            cookies_path = session_info["cookies_path"]
            await browser.cookies.load(cookies_path)
            page = await browser.get("https://www.sofi.com/wealth/app/overview")
            page.add_handler(cdp_network.ResponseReceivedExtraInfo, collector.handle_response_extra_info)
            await wait_for_ready_state(page)

            current_url = await get_page_url(page)
            if current_url and "overview" in current_url:
                reused = await _collect_all_cookies(browser, page, collector)
                if "SOFI_SESSION" in reused or "SOFI_LOGIN" in reused:
                    return reused
                print("Cached SoFi cookies carry no session cookie; logging in fresh")
        except Exception:
            pass

        # The cached session did not work. Drop its cookies before logging in
        # fresh: a stale Auth0 session/state cookie poisons the new login
        # transaction, so the form submits and bounces straight back to the
        # login page with no error rendered. A clean jar logs in reliably.
        try:
            await browser.cookies.clear()
        except Exception as exc:
            print(f"Warning: could not clear SoFi cookies before login: {exc}")

        # Fresh login
        page = await browser.get("https://www.sofi.com/wealth/app")
        page.add_handler(cdp_network.ResponseReceivedExtraInfo, collector.handle_response_extra_info)
        await wait_for_ready_state(page)

        # Check if already logged in
        current_url = await get_page_url(page)
        if current_url and "overview" in current_url:
            return await _collect_all_cookies(browser, page, collector)

        # Auth0's login form is client-rendered: readyState reaches "complete"
        # before the validator JS attaches, and typing into the form before that
        # leaves the value uncommitted (the same failure fill_field exists to
        # avoid). Give the page time to settle before touching any field.
        await asyncio.sleep(4)

        # Enter credentials via fill_field: a bare send_keys leaves Auth0's
        # validator seeing an empty password, which silently blocks submit.
        try:
            username_input = await page.select("input[id=username]", timeout=10)
            if username_input:
                await fill_field(username_input, username)
        except asyncio.TimeoutError:
            pass

        try:
            password_input = await page.select("input[id=password]", timeout=10)
        except (asyncio.TimeoutError, AttributeError):
            password_input = None
        if password_input is None:
            try:
                password_input = await page.select("input[type=password]", timeout=5)
            except (asyncio.TimeoutError, AttributeError):
                password_input = None
        if password_input is not None:
            await fill_field(password_input, password)

        # Submit with a TRUSTED click. The JS click zendriver's Element.click()
        # performs is ignored by Auth0's login gate, which re-renders the form
        # (clearing the password) exactly as if the credentials were wrong. The
        # form's own submit button is preferred over a text match so we hit the
        # element the form is actually wired to.
        login_button = None
        try:
            login_button = await page.select("form button[type=submit]", timeout=5)
        except (asyncio.TimeoutError, AttributeError):
            login_button = None

        if login_button is None:
            try:
                login_button = await page.find("Log In", best_match=True, timeout=5)
            except asyncio.TimeoutError:
                login_button = None

        if login_button is None:
            print("SoFi login submit button not found")
            return None

        await trusted_click(login_button)

        await wait_for_ready_state(page)

        # Handle 2FA if needed
        twofa_input = None
        current_url = await get_page_url(page)

        if not (current_url and "overview" in current_url):
            try:
                twofa_input = await page.select("input[id=code]", timeout=3)
            except (asyncio.TimeoutError, AttributeError):
                twofa_input = None

            if not twofa_input:
                await asyncio.sleep(2)
                current_url = await get_page_url(page)

                if not (current_url and "overview" in current_url):
                    try:
                        twofa_input = await page.select("input[id=code]", timeout=2)
                    except (asyncio.TimeoutError, AttributeError):
                        twofa_input = None

        if twofa_input:
            try:
                remember = await page.select("input[id=rememberBrowser]", timeout=5)
                if remember:
                    await remember.click()
            except asyncio.TimeoutError:
                pass

            if totp_secret:
                totp = pyotp.TOTP(totp_secret)
                code = totp.now()
                await fill_field(twofa_input, code)
            else:
                print("SoFi 2FA required. Please check your device for the code.")
                from tui.input_handler import tui_async_input  # type: ignore[import-untyped]

                sms_code = await tui_async_input("Enter SoFi 2FA code: ")
                await fill_field(twofa_input, sms_code)

            try:
                verify_button = None
                try:
                    verify_button = await page.select(
                        "form button[type=submit]", timeout=3
                    )
                except (asyncio.TimeoutError, AttributeError):
                    verify_button = None
                if verify_button is None:
                    verify_button = await page.find("Verify Code", timeout=5)
                if verify_button:
                    await trusted_click(verify_button)
            except asyncio.TimeoutError:
                pass

            await wait_for_ready_state(page)

        # Handle second challenge page
        current_url = await get_page_url(page)
        if current_url and "overview" not in current_url:
            if isinstance(current_url, str) and "challenge" in current_url.lower():
                print("SoFi second challenge detected. Please complete it manually.")
                from tui.input_handler import tui_async_input  # type: ignore[import-untyped]

                await tui_async_input(
                    "Press Enter after completing the SoFi challenge..."
                )
                await asyncio.sleep(2)

        # Assert login actually succeeded before handing cookies back. Without this
        # the anonymous pre-login cookie jar is indistinguishable from an
        # authenticated one, so every caller treats a failed login as a success and
        # only discovers it as a downstream 401.
        if not await _await_authenticated(page):
            reason = await _describe_login_failure(page)
            print(f"SoFi login did not complete: {reason}")
            return None

        cookies = await _collect_all_cookies(browser, page, collector)

        # Persist the jar so the device-trust cookies (did/kdt/auth0-mf) survive to
        # the next run instead of forcing a fresh MFA challenge every time.
        try:
            await browser.cookies.save(session_info["cookies_path"])
        except Exception as exc:  # non-fatal: auth succeeded either way
            print(f"Warning: could not save SoFi cookies: {exc}")

        return cookies

    finally:
        await stop_browser(browser)


async def _sofi_get_cookies(session_info):
    """Get SoFi cookies, authenticating if necessary. Caches in session."""
    cached = session_info.get("_cached_cookies")
    if cached:
        return cached

    cookies = await _sofi_authenticate(session_info)
    if cookies:
        session_info["_cached_cookies"] = cookies
    return cookies


async def _sofi_get_stock_price(symbol):
    """Fetch current stock price for a symbol."""
    try:
        url = f"https://www.sofi.com/wealth/backend/api/v1/tearsheet/quote?symbol={symbol}&productSubtype=BROKERAGE"
        response = await asyncio.to_thread(
            curl_requests.get,
            url,
            impersonate="chrome",
            headers=_build_sofi_headers(),
        )

        if response.status_code == 200:
            data = response.json()
            price = data.get("price")
            if price:
                return round(float(price), 2)

        print(f"Failed to fetch SoFi stock price for {symbol}")
        return None
    except Exception as e:
        print(f"Error fetching SoFi stock price for {symbol}: {e}")
        return None


async def _sofi_get_funded_accounts(cookies):
    """Get list of funded SoFi accounts."""
    try:
        url = (
            "https://www.sofi.com/wealth/backend/api/v1/user/funded-brokerage-accounts"
        )
        response = await asyncio.to_thread(
            curl_requests.get,
            url,
            impersonate="chrome",
            headers=_build_sofi_headers(),
            cookies=cookies,
        )

        if response.status_code == 200:
            return response.json()

        print("Failed to fetch SoFi funded accounts")
        return None
    except Exception as e:
        print(f"Error fetching SoFi funded accounts: {e}")
        return None


def _sofi_order_succeeded(result):
    """Determine whether a SoFi order response body indicates success.

    SoFi confirms a placed order with an ``orderId`` plus a confirmation
    header. The header wording has drifted over time ("Your order is placed."
    -> "Your order has been placed"), so a truthy ``orderId`` is treated as the
    authoritative signal, with a "placed" header match as a fallback.
    """
    if not isinstance(result, dict):
        return False
    if result.get("orderId"):
        return True
    header = result.get("header") or ""
    return "placed" in header.lower()


async def _sofi_place_order(
    symbol, quantity, limit_price, account_id, order_type, cookies, csrf_token
):
    """Place a limit or market order on SoFi.

    Returns:
        (True, None): Order placed successfully
        (False, error_text): Order failed, error_text contains response body
    """
    try:
        payload = {
            "operation": order_type,
            "quantity": str(quantity),
            "time": "DAY",
            "type": "LIMIT" if limit_price else "MARKET",
            "symbol": symbol,
            "accountId": account_id,
            "tradingSession": "CORE_HOURS",
        }

        if limit_price:
            payload["limitPrice"] = limit_price

        url = "https://www.sofi.com/wealth/backend/api/v1/trade/order"
        response = await asyncio.to_thread(
            curl_requests.post,
            url,
            impersonate="chrome",
            json=payload,
            headers=_build_sofi_headers(csrf_token),
            cookies=cookies,
        )

        if response.status_code == 200:
            result = response.json()
            if _sofi_order_succeeded(result):
                return (True, None)

        error_text = response.text
        print(f"Failed to place SoFi order for {symbol}: {error_text}")
        return (False, error_text)
    except Exception as e:
        print(f"Error placing SoFi order for {symbol}: {e}")
        return (False, str(e))


async def sofiValidate(side, qty, ticker, price):
    """Validate order via SoFi price check.

    Returns:
        (True, ""): Ticker is valid and tradeable
        (False, reason): Ticker not found
        (None, ""): No credentials
    """
    await rate_limiter.wait_if_needed("SoFi")

    from .session_manager import session_manager

    session = await session_manager.get_session("SoFi")
    if not session:
        return (None, "")

    try:
        stock_price = await _sofi_get_stock_price(ticker)
        if stock_price is None:
            return (False, "Ticker not found or not tradeable")
        return (True, "")
    except Exception as e:
        return (False, str(e).split("\n")[0][:100])


async def sofiTrade(side, qty, ticker, price):
    """Execute a trade on SoFi.

    Returns:
        True: Trade executed successfully on at least one account
        False: Trade failed on all accounts
        None: No credentials (broker skipped)
    """
    await rate_limiter.wait_if_needed("SoFi")

    from .session_manager import session_manager

    session = await session_manager.get_session("SoFi")
    if not session:
        print("No SoFi credentials supplied, skipping")
        return None

    try:
        cookies = await _sofi_get_cookies(session)
        if not cookies:
            print("Failed to authenticate with SoFi")
            return False

        csrf_token = cookies.get("SOFI_CSRF_COOKIE") or cookies.get("SOFI_R_CSRF_TOKEN")
        if not csrf_token:
            print("Failed to get SoFi CSRF token")
            return False

        if not price:
            stock_price = await _sofi_get_stock_price(ticker)
            if not stock_price:
                print(f"Failed to get price for {ticker}")
                return False

            if side == "buy":
                price = round(stock_price + 0.01, 2)
            else:
                price = round(stock_price - 0.01, 2)

        accounts = await _sofi_get_funded_accounts(cookies)
        if not accounts:
            print("No funded SoFi accounts found")
            return False

        order_type = "BUY" if side == "buy" else "SELL"
        success_count = 0
        failure_count = 0

        for account in accounts:
            account_id = account["accountId"]
            account_type = account.get("accountType", "Unknown")

            if side == "buy":
                buying_power = account.get("accountBuyingPower", 0)
                total_cost = price * qty

                if total_cost > buying_power:
                    print(f"Insufficient buying power in SoFi {account_type} account")
                    failure_count += 1
                    continue

            ok, error_text = await _sofi_place_order(
                ticker, qty, price, account_id, order_type, cookies, csrf_token
            )

            if ok:
                action_str = "Bought" if side == "buy" else "Sold"
                print(f"{action_str} {ticker} on SoFi {account_type} account")
                success_count += 1
            else:
                print(f"Failed to {side} {ticker} on SoFi {account_type} account")
                failure_count += 1

                if error_text and "cannot be traded" in error_text:
                    print(
                        f"{ticker} cannot be traded on SoFi, skipping remaining accounts"
                    )
                    break

        return success_count > 0

    except Exception as e:
        print(f"Error during SoFi trade: {e}")
        traceback.print_exc()
        return False


async def sofiGetHoldings(ticker=None):
    """Get holdings from SoFi accounts."""
    await rate_limiter.wait_if_needed("SoFi")

    from .session_manager import session_manager

    session = await session_manager.get_session("SoFi")
    if not session:
        print("No SoFi credentials supplied, skipping")
        return None

    try:
        cookies = await _sofi_get_cookies(session)
        if not cookies:
            print("Failed to authenticate with SoFi")
            return None

        # Get account information (cookies must be dict[str, str] for curl_cffi)
        cookies_str: dict[str, str] = {k: v for k, v in cookies.items() if v is not None}
        accounts_response = await asyncio.to_thread(
            curl_requests.get,
            "https://www.sofi.com/wealth/backend/v1/json/accounts",
            impersonate="chrome",
            headers=_build_sofi_headers(),
            cookies=cookies_str,
        )

        if accounts_response.status_code != 200:
            print(f"Failed to fetch SoFi account information (status {accounts_response.status_code})")
            return None

        accounts_data = accounts_response.json()
        holdings_data = {}

        for account in accounts_data:
            account_id = account["id"]
            account_number = account["apexAccountId"]

            holdings_url = f"https://www.sofi.com/wealth/backend/api/v3/account/{account_id}/holdings?accountDataType=INTERNAL"
            holdings_response = await asyncio.to_thread(
                curl_requests.get,
                holdings_url,
                impersonate="chrome",
                headers=_build_sofi_headers(),
                cookies=cookies_str,
            )

            if holdings_response.status_code != 200:
                continue

            holdings_json = holdings_response.json()
            formatted_positions = []

            for holding in holdings_json.get("holdings", []):
                symbol = holding.get("symbol")

                if not symbol or symbol == "|CASH|":
                    continue

                if ticker and symbol.upper() != ticker.upper():
                    continue

                shares = float(holding.get("shares", 0))
                price = float(holding.get("price", 0))

                cost_basis = float(holding.get("costBasis", 0))
                if cost_basis == 0 and "avgCost" in holding:
                    avg_cost = float(holding.get("avgCost", 0))
                    cost_basis = avg_cost * shares

                formatted_positions.append(
                    {
                        "symbol": symbol,
                        "quantity": shares,
                        "cost_basis": cost_basis,
                        "current_value": price * shares,
                    }
                )

            if formatted_positions:
                holdings_data[account_number] = formatted_positions

        return holdings_data if holdings_data else None

    except Exception as e:
        print(f"Error getting SoFi holdings: {e}")
        traceback.print_exc()
        return None


async def get_sofi_session(session_manager):
    """Get or create SoFi session using browser automation."""
    if "sofi" not in session_manager._initialized:
        SOFI_USER = os.getenv("SOFI_USER")
        SOFI_PASS = os.getenv("SOFI_PASS")
        SOFI_TOTP = os.getenv("SOFI_TOTP")  # Optional TOTP secret

        if not (SOFI_USER and SOFI_PASS):
            session_manager.sessions["sofi"] = None
            session_manager._initialized.add("sofi")
            return None

        try:
            os.makedirs("./tokens/", exist_ok=True)

            sofi_session = {
                "username": SOFI_USER,
                "password": SOFI_PASS,
                "totp_secret": SOFI_TOTP,
                "cookies_path": "./tokens/sofi_cookies.pkl",
            }

            session_manager.sessions["sofi"] = sofi_session
            print("✓ SoFi credentials loaded")
        except Exception as e:
            print(f"✗ Failed to initialize SoFi session: {e}")
            session_manager.sessions["sofi"] = None

        session_manager._initialized.add("sofi")

    return session_manager.sessions.get("sofi")
