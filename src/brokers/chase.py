"""Chase Invest broker integration using zendriver."""

import os
import json
import asyncio
import logging
import traceback
import uuid
from brokers.browser_utils import BrowserBrokerClient, create_browser, headless_from_env, stop_browser, get_page_url, get_page_title, wait_for_ready_state, poll_for_condition
from brokers.base import broker_event, format_qty

_SVC = "https://secure.chase.com/svc/wr/dwm/secure/gateway/investments"

POSITIONS_URL = f"{_SVC}/servicing/inquiry-maintenance/digital-investment-positions/v2/positions"
ACCOUNT_OPTIONS_URL = "https://secure.chase.com/svc/rr/accounts/secure/v2/portfolio/account/options/list2"

# Trade API endpoints (captured via XHR interception 2026-02-25)
QUOTE_URL = f"{_SVC}/servicing/inquiry-maintenance/digital-equity-quote/v1/quotes"
CASH_VIOLATIONS_URL = f"{_SVC}/servicing/inquiry-maintenance/digital-equity-quote/v2/cash-trade-violations"
BALANCE_SUMMARY_URL = f"{_SVC}/transactions/transaction-capture/digital-trade-order-entry/v1/account/balance/summaries"
OPEN_ORDERS_URL = f"{_SVC}/servicing/inquiry-maintenance/digital-trade-orders/v1/summaries"
BUY_VALIDATE_URL = f"{_SVC}/servicing/investor-servicing/digital-equity-trades/v1/buy-order-validations"
BUY_ORDERS_URL = f"{_SVC}/servicing/investor-servicing/digital-equity-trades/v1/buy-orders"
SELL_VALIDATE_URL = f"{_SVC}/servicing/investor-servicing/digital-equity-trades/v1/sell-order-validations"
SELL_ORDERS_URL = f"{_SVC}/servicing/investor-servicing/digital-equity-trades/v1/sell-orders"
ORDER_STATUS_URL = f"{_SVC}/servicing/inquiry-maintenance/digital-trade-orders/v1/statuses"

# Chase orderStatusCode values that mean the order actually executed. Anything
# else — OPEN (accepted but unfilled), CANCELLED, UNKNOWN, or a missing status —
# must NOT be counted as a completed trade, or the downstream sweep will treat
# unsold shares as sold and double-sell / skip re-checking them.
_CHASE_FILLED_STATUSES = {"FULLY_EXECUTED", "PARTIALLY_EXECUTED"}

# Statuses at which polling can stop: a fill or a hard cancel. OPEN is
# deliberately NOT terminal — a freshly submitted order often passes through
# OPEN before it fills, so we must keep polling (up to the timeout) instead of
# bailing early and reporting the leg unfilled (which would make the sweep
# retry and double-sell).
_CHASE_TERMINAL_STATUSES = _CHASE_FILLED_STATUSES | {"CANCELLED"}


def _chase_order_filled(status_code) -> bool:
    """True only when ``status_code`` indicates the order actually executed."""
    return status_code in _CHASE_FILLED_STATUSES


def _chase_status_is_terminal(status_code) -> bool:
    """True when polling can stop (order filled or hard-cancelled)."""
    return status_code in _CHASE_TERMINAL_STATUSES


# Trade UI entry point (still used to establish authenticated fetch context)
def _amount(pos: dict, field: str) -> float | None:
    """A `{field: {"baseValueAmount": n}}` dollar amount, rounded to cents;
    None when it is absent or unreadable."""
    try:
        return round(float(pos[field]["baseValueAmount"]), 2)
    except (KeyError, TypeError, ValueError):
        return None


def parse_position(pos: dict) -> dict | None:
    """One positions-API row as a holdings position; None for a row naming
    no security or holding no shares.

    The quantity is what the sweep reads, so a row whose quantity cannot be
    read raises: dropping it would read a held position as none held. The
    dollar fields are display only and read as None when unreadable."""
    sec_detail = pos.get("securityIdDetail") or {}
    symbol = sec_detail.get("symbolSecurityIdentifier") or sec_detail.get(
        "snapQuoteOptionSymbolCode", ""
    )
    if not symbol:
        return None
    try:
        quantity = float(pos["tradedUnitQuantity"])
    except (KeyError, TypeError, ValueError) as e:
        raise RuntimeError(
            f"Chase position {symbol}: unreadable quantity "
            f"{pos.get('tradedUnitQuantity')!r}"
        ) from e
    if quantity <= 0:
        return None
    cost_basis = _amount(pos, "tradedCost")
    return {
        "symbol": symbol,
        "quantity": quantity,
        "price": _amount(pos, "marketPrice"),
        "cost_basis": cost_basis or None,
        "current_value": _amount(pos, "marketValue"),
        "unrealized_gl": _amount(pos, "unrealizedGainLoss"),
    }


TRADE_ENTRY_URL ="https://secure.chase.com/web/auth/dashboard#/dashboard/oi-trade/equity/entry"
logger = logging.getLogger(__name__)


class ChaseLoginIncomplete(Exception):
    """The Chase login never reached a signed-in page."""


class ChaseClient(BrowserBrokerClient):
    """Chase Invest: browser login, then Chase's own JSON API through the page."""

    async def _authenticate(self):
        """Authenticate with Chase using browser automation."""
        try:
            self._browser = await create_browser(
                headless=self._headless, user_agent=None
            )

            self._page = await self._browser.get(
                "https://secure.chase.com/web/auth/?fromOrigin=https://secure.chase.com"
            )
            await wait_for_ready_state(self._page)
            broker_event("Chase login page loaded", logger=logger)

            try:
                await self._page.wait_for(
                    selector="input[type=password]", timeout=20
                )
            except asyncio.TimeoutError:
                broker_event("Login form not found after 20s", level="warning", logger=logger)

            # Enter username (selector from chaseinvest-api)
            use_js_login = False
            username_input = None
            username_selectors = [
                "#userId-input-field-input",
                "input[name='userId']",
                "input[id*='userId']",
                "input[autocomplete='username']",
                "input[type='text']",
            ]
            for selector in username_selectors:
                try:
                    username_input = await self._page.select(selector, timeout=5)
                    if username_input:
                        break
                except (asyncio.TimeoutError, AttributeError, RuntimeError, TypeError):
                    continue
            if not username_input:
                username_json = json.dumps(self._username)
                password_json = json.dumps(self._password)
                js_script = """
                (() => {
                    const findInput = (selectors) => {
                        for (const sel of selectors) {
                            const el = document.querySelector(sel);
                            if (el) return el;
                        }
                        return null;
                    };
                    const userSelectors = [
                        '#userId-input-field-input',
                        'input[name="userId"]',
                        'input[id*="userId"]',
                        'input[autocomplete="username"]',
                        'input[type="text"]'
                    ];
                    const passSelectors = [
                        '#password-input-field-input',
                        'input[name="password"]',
                        'input[type="password"]',
                        'input[autocomplete="current-password"]'
                    ];
                    const userEl = findInput(userSelectors);
                    const passEl = findInput(passSelectors);
                    if (userEl) {
                        userEl.focus();
                        userEl.value = __USERNAME__;
                        userEl.dispatchEvent(new Event('input', { bubbles: true }));
                        userEl.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                    if (passEl) {
                        passEl.focus();
                        passEl.value = __PASSWORD__;
                        passEl.dispatchEvent(new Event('input', { bubbles: true }));
                        passEl.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                    const buttonSelectors = [
                        '#signin-button',
                        'button[type="submit"]',
                        'button[id*="signin"]',
                        'button[id*="sign"]'
                    ];
                    let buttonEl = null;
                    for (const sel of buttonSelectors) {
                        const el = document.querySelector(sel);
                        if (el) {
                            buttonEl = el;
                            break;
                        }
                    }
                    if (!buttonEl) {
                        const buttons = Array.from(document.querySelectorAll('button'));
                        buttonEl = buttons.find(btn => {
                            const text = (btn.innerText || '').toLowerCase();
                            return text.includes('sign in') || text.includes('log on');
                        }) || null;
                    }
                    if (buttonEl) buttonEl.click();
                    return {
                        userFound: Boolean(userEl),
                        passFound: Boolean(passEl),
                        buttonFound: Boolean(buttonEl)
                    };
                })()
                """
                js_script = js_script.replace("__USERNAME__", username_json)
                js_script = js_script.replace("__PASSWORD__", password_json)
                js_result = await self._page.evaluate(js_script)
                if not js_result or not (
                    js_result.get("userFound") and js_result.get("passFound")
                ):
                    raise Exception(
                        "Could not find username/password input on login page"
                    )
                broker_event("Filled login form via JS fallback", logger=logger)
                broker_event(
                    "Login credentials submitted, waiting for authentication...",
                    logger=logger,
                )
                await asyncio.sleep(5)
                use_js_login = True

            if not use_js_login:
                if not username_input:
                    raise Exception("Could not find username input on login page")
                await username_input.click()
                await username_input.clear_input()
                await username_input.send_keys(self._username)
                await asyncio.sleep(0.5)

            if not use_js_login:
                password_input = None
                password_selectors = [
                    "#password-input-field-input",
                    "input[name='password']",
                    "input[type='password']",
                    "input[autocomplete='current-password']",
                ]
                for selector in password_selectors:
                    try:
                        password_input = await self._page.select(selector, timeout=5)
                        if password_input:
                            break
                    except (
                        asyncio.TimeoutError,
                        AttributeError,
                        RuntimeError,
                        TypeError,
                    ):
                        continue
                if not password_input:
                    raise Exception("Could not find password input on login page")
                await password_input.send_keys(self._password)
                await asyncio.sleep(0.5)

            if not use_js_login:
                signin_button = None
                signin_selectors = [
                    "#signin-button",
                    "button[type='submit']",
                    "button[id*='signin']",
                    "button[id*='sign']",
                ]
                for selector in signin_selectors:
                    try:
                        signin_button = await self._page.select(selector, timeout=5)
                        if signin_button:
                            break
                    except (
                        asyncio.TimeoutError,
                        AttributeError,
                        RuntimeError,
                        TypeError,
                    ):
                        continue
                if not signin_button:
                    try:
                        signin_button = await self._page.find("Sign in", best_match=True)
                    except (
                        asyncio.TimeoutError,
                        AttributeError,
                        RuntimeError,
                        TypeError,
                    ):
                        signin_button = None
                if not signin_button:
                    try:
                        signin_button = await self._page.find("Log on", best_match=True)
                    except (
                        asyncio.TimeoutError,
                        AttributeError,
                        RuntimeError,
                        TypeError,
                    ):
                        signin_button = None
                if not signin_button:
                    raise Exception("Could not find sign-in button on login page")
                await signin_button.click()

                broker_event(
                    "Login credentials submitted, waiting for authentication...",
                    logger=logger,
                )
                await asyncio.sleep(5)

            current_url = await get_page_url(self._page)
            page_text = await self._page.evaluate("document.body?.innerText || ''")

            broker_event(f"Post-login URL: {current_url}", logger=logger)
            broker_event(
                f"Post-login page preview: {page_text[:300]}...", logger=logger
            )

            url_lower = current_url.lower()
            text_lower = page_text.lower()
            needs_verification = (
                "verification" in url_lower
                or "mfa" in url_lower
                or "authenticate" in url_lower
                or "identify" in url_lower
                or "recognizeuser" in url_lower
                or "verify" in text_lower
                or ("send" in text_lower and "code" in text_lower)
                or ("confirm" in text_lower and "phone" in text_lower)
                or "push notification" in text_lower
                or "check your phone" in text_lower
            )

            if needs_verification:
                clicked_notify = await self._page.evaluate("""
                    (() => {
                        // Strategy 1: Click the radio input directly
                        const radios = document.querySelectorAll('input[type="radio"]');
                        for (const radio of radios) {
                            const label = radio.closest('label') || radio.parentElement;
                            const text = (label?.textContent || '').toLowerCase();
                            if (text.includes('send a notification')) {
                                radio.click();
                                return {method: 'radio', tag: radio.tagName};
                            }
                        }
                        // Strategy 2: Click the label element
                        const labels = document.querySelectorAll('label');
                        for (const label of labels) {
                            if (label.textContent?.toLowerCase().includes('send a notification')) {
                                label.click();
                                return {method: 'label', tag: label.tagName};
                            }
                        }
                        // Strategy 3: Click any element with that text (narrowest match)
                        const all = document.querySelectorAll('span, div, a, button');
                        let best = null;
                        for (const el of all) {
                            const text = (el.textContent || '').trim().toLowerCase();
                            if (text.includes('send a notification')) {
                                if (!best || el.textContent.length < best.textContent.length) {
                                    best = el;
                                }
                            }
                        }
                        if (best) {
                            best.click();
                            return {method: 'text', tag: best.tagName};
                        }
                        return null;
                    })()
                """)

                if clicked_notify:
                    broker_event(
                        f"Selected 'Send a notification to my phone' via {clicked_notify.get('method')}",
                        logger=logger,
                    )
                    await asyncio.sleep(2)

                    clicked_next = await self._page.evaluate("""
                        (() => {
                            const btns = Array.from(document.querySelectorAll('button'));
                            const next = btns.find(b => {
                                const text = b.textContent.trim().toLowerCase();
                                return text === 'next';
                            });
                            if (next && !next.disabled) { next.click(); return true; }
                            return false;
                        })()
                    """)
                    if clicked_next:
                        broker_event("Clicked 'Next' to send push notification", logger=logger)
                    else:
                        broker_event("'Next' button not found or disabled", level="warning", logger=logger)

                    await asyncio.sleep(3)

                    post_next_text = await self._page.evaluate("document.body?.innerText || ''")
                    post_next_url = await get_page_url(self._page)
                    logger.debug("Post-Next URL: %s", post_next_url)
                    logger.debug("Post-Next page text: %s", post_next_text[:500])

                    step2_lower = post_next_text.lower()
                    if "we sent" in step2_lower or "check your" in step2_lower or "approve" in step2_lower:
                        broker_event("Push notification sent, waiting for approval...", logger=logger)
                    elif "send a notification" in step2_lower:
                        # Still on step 1 — selection didn't take effect
                        broker_event(
                            "Still on verification step 1 — radio selection may not have worked",
                            level="warning",
                            logger=logger,
                        )
                else:
                    broker_event(
                        "Could not find 'Send a notification' option",
                        level="warning",
                        logger=logger,
                    )

                broker_event(
                    "Waiting for verification to complete (up to 2 minutes)...",
                    level="warning",
                    logger=logger,
                )

                # Poll: look for the page to leave the verification flow entirely.
                # The URL may keep "recognizeuser" during step 2, so primarily check
                # for the dashboard/overview page or absence of verification page text.
                async def _check_verification_done():
                    url = (await get_page_url(self._page)).lower()
                    if "dashboard" in url or "overview" in url:
                        return True
                    if "recognizeuser" not in url and "authenticate" not in url and "verification" not in url:
                        return True
                    text = (await self._page.evaluate("document.body?.innerText || ''") or "").lower()
                    if "we sent" in text or "check your" in text or "push notification" in text:
                        return False
                    if "send a notification" in text or "how should we" in text:
                        return False
                    # No verification text found — likely moved past it
                    return True

                if not await poll_for_condition(_check_verification_done, timeout=120, interval=2):
                    if clicked_notify:
                        why = "approve the Chase push on your phone while the login waits"
                    else:
                        why = (
                            "no push was sent: the page's contact-method chooser "
                            "has no 'Send a notification' option this code can pick"
                        )
                    raise ChaseLoginIncomplete(
                        "Chase device verification was not completed within 2 minutes "
                        f"(Chase does not recognize this browser; {why})"
                    )
                broker_event("✓ Verification completed successfully", logger=logger)

            async def _check_processing_done():
                url = (await get_page_url(self._page)).lower()
                return "processstatus" not in url

            await poll_for_condition(_check_processing_done, timeout=60, interval=2)

            broker_event("Navigating to Chase dashboard...", logger=logger)
            await self._page.get(
                "https://secure.chase.com/web/auth/dashboard#/dashboard/overview"
            )

            async def _check_dashboard_loaded():
                text = await self._page.evaluate("document.body?.innerText || ''")
                return text and len(text.strip()) > 200

            dashboard_loaded = await poll_for_condition(
                _check_dashboard_loaded, timeout=30, interval=1
            )

            current_url = await get_page_url(self._page)

            if not dashboard_loaded:
                title = await get_page_title(self._page)
                raise ChaseLoginIncomplete(
                    f"Chase login did not reach the dashboard (page title {title!r})"
                )

            if "logon" in current_url.lower() or "signin" in current_url.lower():
                broker_event(
                    "✗ Chase login failed - still on login page",
                    level="error",
                    logger=logger,
                )
                broker_event(
                    f"Current URL: {current_url}", level="warning", logger=logger
                )
                raise Exception("Chase login failed")

            broker_event("✓ Chase authenticated successfully", logger=logger)
            self._is_authenticated = True

        except Exception as e:
            broker_event(
                f"Error during Chase authentication: {e}",
                level="error",
                logger=logger,
                exc=e,
            )
            traceback.print_exc()
            if self._browser:
                await stop_browser(self._browser)
                self._browser = None
            self._is_authenticated = False
            raise

    async def _call_chase_api(self, url, method="POST", content_type="application/json", body=None):
        """Execute a fetch() call in the browser context.

        Uses a window-stash pattern because zendriver's evaluate() does not
        properly await async IIFEs (returns {} instead of the resolved value).
        We fire the fetch, store the result on window, then read it back.

        Returns the parsed JSON response, or None on failure.
        """
        body_js = json.dumps(body) if body else "undefined"
        stash_key = f"__chaseApi_{uuid.uuid4().hex[:8]}"

        fire_js = f"""
            (function() {{
                window['{stash_key}'] = null;
                fetch('{url}', {{
                    method: '{method}',
                    credentials: 'include',
                    headers: {{
                        'Accept': 'application/json, text/plain, */*',
                        'Content-Type': '{content_type}',
                        'x-jpmc-csrf-token': 'NONE'
                    }},
                    body: {body_js}
                }}).then(function(response) {{
                    return response.text().then(function(text) {{
                        if (response.ok) {{
                            try {{
                                window['{stash_key}'] = JSON.parse(text);
                            }} catch (e) {{
                                window['{stash_key}'] = {{ error: 'parse', text: text.substring(0, 1000) }};
                            }}
                        }} else {{
                            window['{stash_key}'] = {{ error: response.status, text: text.substring(0, 500) }};
                        }}
                    }});
                }}).catch(function(e) {{
                    window['{stash_key}'] = {{ error: e.message }};
                }});
                return 'started';
            }})()
        """

        await self._page.evaluate(fire_js)

        async def _check_result():
            result = await self._page.evaluate(f"window['{stash_key}']")
            return result is not None

        if not await poll_for_condition(_check_result, timeout=10, interval=0.5):
            logger.debug("API call to %s timed out waiting for response", url)
            return None

        result = await self._page.evaluate(f"window['{stash_key}']")

        await self._page.evaluate(f"delete window['{stash_key}']")

        return result

    async def _get_account_ids(self):
        """All investment account ids; raises when the account list cannot be read.

        An unreadable list is an error, not an empty one: a 401 here means the
        session is not signed in, which "no accounts" would hide.
        """
        self._accounts = None

        broker_event("Fetching account IDs via API...", logger=logger)

        # Navigate to investments page to establish proper context for API calls
        await self._page.get(
            "https://secure.chase.com/web/auth/dashboard#/dashboard/investments"
        )
        await asyncio.sleep(3)

        api_response = await self._call_chase_api(
            ACCOUNT_OPTIONS_URL,
            content_type="application/x-www-form-urlencoded",
            body="filterOption=ALL",
        )

        logger.debug("Account options API response: %s", str(api_response)[:500])

        if not api_response or "error" in api_response:
            if not api_response:
                raise RuntimeError("Account options API failed: no response")
            detail = str(api_response.get("text") or "")[:200]
            raise RuntimeError(
                f"Account options API failed: {api_response.get('error', 'Unknown')}"
                + (f" {detail}" if detail else "")
            )

        accounts = api_response.get("accounts", [])
        account_metadata = []
        account_ids = []

        for acct in accounts:
            account_id = acct.get("accountId")
            if not account_id:
                continue
            account_ids.append(account_id)
            account_metadata.append({
                "id": account_id,
                "name": acct.get("nickname") or acct.get("mask") or account_id,
                "mask": acct.get("mask") or "",
                "retirement": acct.get("retirement", False),
            })

        if account_metadata:
            self._accounts = account_metadata

        broker_event(f"Found {len(account_ids)} account(s)", logger=logger)
        for acct in account_metadata:
            broker_event(f"  - {acct['name']} ({acct['id']})", logger=logger)

        return account_ids

    async def _fetch_holdings_json(self, account_id):
        """Fetch holdings for a specific account using the correct POST API."""
        holdings = []

        try:
            request_body = json.dumps({
                "selectorIdentifier": account_id,
                "selectorCode": "ACCOUNT",
                "intradayUpdateIndicator": True,
                "topPositionsRequestedRecordCount": 50,
                "accountStatusIndicator": True,
                "moversRequestedRecordCount": 5,
            })

            api_response = await self._call_chase_api(
                POSITIONS_URL,
                content_type="application/json",
                body=request_body,
            )

            logger.debug("Positions API response for %s: %s", account_id, str(api_response)[:500])

            if not api_response or "error" in api_response:
                error_msg = api_response.get("error", "Unknown") if api_response else "No response"
                raise RuntimeError(f"Positions API failed for {account_id}: {error_msg}")

            for pos in api_response.get("positions", []):
                position = parse_position(pos)
                if position is not None:
                    holdings.append(position)

            cash_summary = api_response.get("cashSweepPositionSummary", {})
            for pos in cash_summary.get("positions", []):
                try:
                    market_value = float(pos.get("marketValue", {}).get("baseValueAmount", 0))
                    if market_value <= 0:
                        continue

                    holdings.append({
                        "symbol": "CASH",
                        "quantity": market_value,
                        "price": 1.0,
                        "cost_basis": round(market_value, 2),
                        "current_value": round(market_value, 2),
                        "unrealized_gl": 0.0,
                    })
                except (ValueError, TypeError, AttributeError) as e:
                    logger.debug("Error parsing cash position: %s", e)
                    continue

        except Exception as e:
            raise RuntimeError(f"Error fetching holdings for account {account_id}: {e}") from e

        return holdings

    async def get_holdings(self, ticker=None):
        """Get holdings from all Chase accounts.

        Args:
            ticker: Optional ticker symbol to filter holdings

        Returns:
            ``{account: [position, ...]}``; ``{}`` when nothing is held. Raises
            ``RuntimeError`` when holdings cannot be read.
        """
        await self._ensure_authenticated()

        all_holdings = {}

        try:
            account_ids = await self._get_account_ids()

            if not account_ids:
                raise RuntimeError("No Chase accounts found")

            broker_event(f"Fetching holdings for {len(account_ids)} account(s)", logger=logger)

            for account_id in account_ids:
                holdings = await self._fetch_holdings_json(account_id)

                if ticker:
                    holdings = [
                        h for h in holdings if h["symbol"].upper() == ticker.upper()
                    ]

                if holdings:
                    all_holdings[account_id] = holdings
                    broker_event(
                        f"Account {account_id}: {len(holdings)} position(s)",
                        logger=logger,
                    )

        except Exception as e:
            raise RuntimeError(f"Error getting Chase holdings: {e}") from e

        return all_holdings

    async def _trade_impl(self, side, qty, ticker, price):
        """Execute a trade on Chase using the direct API flow.

        Observed endpoints (captured via XHR interception 2026-02-25):
          GET  .../digital-equity-quote/v1/quotes?security-symbol-code={TICKER}&...
          POST .../digital-equity-trades/v1/{buy|sell}-order-validations  → FIX order ID
          POST .../digital-equity-trades/v1/{buy|sell}-orders
          GET  .../digital-trade-orders/v1/statuses?account-identifier=...&order-identifier=...

        Args:
            side: "buy" or "sell"
            qty: Number of shares
            ticker: Stock symbol
            price: Limit price (None = market order)

        Returns:
            True if any account trade succeeded, False otherwise
        """
        await self._ensure_authenticated()

        try:
            account_ids = await self._get_account_ids()
        except Exception as e:
            broker_event(
                f"Could not list Chase accounts for trading: {e}",
                level="error",
                logger=logger,
                exc=e,
            )
            return False
        if not account_ids:
            broker_event("No Chase accounts found for trading", level="error", logger=logger)
            return False

        account_map = {acct["id"]: acct for acct in (self._accounts or [])}
        order_type = "LIMIT" if price else "MARKET"
        validate_url = BUY_VALIDATE_URL if side == "buy" else SELL_VALIDATE_URL
        submit_url = BUY_ORDERS_URL if side == "buy" else SELL_ORDERS_URL

        # Navigate to trade page to establish authenticated API context
        await self._page.get(TRADE_ENTRY_URL)
        await asyncio.sleep(3)

        quote_url = (
            f"{QUOTE_URL}?security-symbol-code={ticker.upper()}"
            f"&security-validate-indicator=true&dollar-based-trading-include-indicator=true"
        )
        quote = await self._call_chase_api(quote_url, method="GET")
        if not quote or "error" in quote:
            broker_event(f"Quote fetch failed for {ticker}: {quote}", level="error", logger=logger)
            return False

        market_price = quote.get("askPriceAmount") if side == "buy" else quote.get("bidPriceAmount")
        dollar_based = quote.get("dollarBasedTradingEligibleIndicator", False)
        actual_price = price if price else market_price

        broker_event(
            f"Quote {ticker}: ask={quote.get('askPriceAmount')} bid={quote.get('bidPriceAmount')} "
            f"→ using {order_type} @ {actual_price}",
            logger=logger,
        )

        success_count = 0

        for account_id in account_ids:
            acct_meta = account_map.get(account_id, {})
            account_name = acct_meta.get("name") or account_id
            broker_event(f"Trading on: {account_name} ({account_id})", logger=logger)

            try:
                # ── Step 2a: Prerequisite calls (establish server-side session) ─
                violations_url = f"{CASH_VIOLATIONS_URL}?digital-account-identifier={account_id}"
                await self._call_chase_api(violations_url, method="GET")

                balance_url = f"{BALANCE_SUMMARY_URL}?account-identifier={account_id}"
                await self._call_chase_api(balance_url, method="GET")

                open_orders_body = json.dumps({
                    "selectorIdentifier": int(account_id),
                    "selectorCode": "ACCOUNT",
                    "securityDescriptionRequiredIndicator": True,
                    "onlyOpenOrdersRequiredIndicator": True,
                    "securitySymbolCode": ticker.upper(),
                    "financialProductTypeCode": ["EQUITY"],
                })
                await self._call_chase_api(OPEN_ORDERS_URL, body=open_orders_body)

                # ── Step 2b: Validate order (get FIX order ID) ───────────────
                validate_body = json.dumps({
                    "accountIdentifier": int(account_id),
                    "marketPriceAmount": actual_price,
                    "orderQuantity": int(qty),
                    "accountTypeCode": "CASH",
                    "timeInForceCode": "DAY",
                    "securitySymbolCode": ticker.upper(),
                    "orderTypeCode": order_type,
                    "tradeChannelName": "DESKTOP",
                    "dollarBasedTradingEligibleIndicator": dollar_based,
                })

                validation = await self._call_chase_api(validate_url, body=validate_body)
                logger.debug("Validation response: %s", validation)

                if not validation or "error" in validation:
                    broker_event(
                        f"Validation failed for {account_name}: {validation}",
                        level="error",
                        logger=logger,
                    )
                    continue

                val_errors = validation.get("tradeErrorMessages", [])
                if val_errors:
                    broker_event(
                        f"Validation errors for {account_name}: {'; '.join(val_errors)}",
                        level="error",
                        logger=logger,
                    )
                    break

                fix_id = validation.get("financialInformationExchangeSystemOrderIdentifier")
                warnings = validation.get("tradeWarningMessages", [])
                if warnings:
                    broker_event(f"Warnings: {'; '.join(warnings)}", level="warning", logger=logger)
                broker_event(f"Validated (FIX: {(fix_id or '')[:8]}...)", logger=logger)

                submit_body_dict = {
                    "accountIdentifier": int(account_id),
                    "orderQuantity": int(qty),
                    "marketPriceAmount": actual_price,
                    "orderTypeCode": order_type,
                    "securitySymbolCode": ticker.upper(),
                    "timeInForceCode": "DAY",
                    "tradeChannelName": "DESKTOP",
                    "accountTypeCode": "CASH",
                    "dollarBasedTradingEligibleIndicator": dollar_based,
                    "financialInformationExchangeSystemOrderIdentifier": fix_id,
                }
                if order_type == "LIMIT":
                    submit_body_dict["limitPriceAmount"] = price

                order_result = await self._call_chase_api(submit_url, body=json.dumps(submit_body_dict))
                logger.debug("Submit response: %s", order_result)

                if not order_result or "error" in order_result:
                    broker_event(
                        f"Order submission failed for {account_name}: {order_result}",
                        level="error",
                        logger=logger,
                    )
                    continue

                submit_errors = order_result.get("tradeErrorMessages", [])
                if submit_errors:
                    broker_event(
                        f"Order rejected for {account_name}: {'; '.join(submit_errors)}",
                        level="error",
                        logger=logger,
                    )
                    break

                order_id = order_result.get("orderIdentifier")
                if not order_id:
                    broker_event(
                        f"No orderIdentifier in response for {account_name}: {order_result}",
                        level="error",
                        logger=logger,
                    )
                    continue

                broker_event(f"Order submitted: {order_id}", logger=logger)

                status_url = (
                    f"{ORDER_STATUS_URL}"
                    f"?account-identifier={account_id}&order-identifier={order_id}"
                )
                async def _check_status():
                    st = await self._call_chase_api(status_url, method="GET")
                    return bool(st and "error" not in st and _chase_status_is_terminal(st.get("orderStatusCode")))

                await poll_for_condition(_check_status, timeout=30, interval=2)
                final_status = await self._call_chase_api(status_url, method="GET")
                status_code = (final_status or {}).get("orderStatusCode", "UNKNOWN")

                action_str = "Bought" if side == "buy" else "Sold"
                if _chase_order_filled(status_code):
                    broker_event(
                        f"✓ {action_str} {format_qty(qty)} × {ticker} on {account_name} — {status_code}",
                        logger=logger,
                    )
                    success_count += 1
                elif status_code == "OPEN":
                    broker_event(
                        f"Order OPEN (unfilled) for {account_name} — not counting as "
                        f"{action_str.lower()} of {format_qty(qty)} × {ticker}",
                        level="warning",
                        logger=logger,
                    )
                else:
                    broker_event(
                        f"Order NOT filled for {account_name}: {status_code} "
                        f"(attempted {action_str.lower()} {format_qty(qty)} × {ticker})",
                        level="error",
                        logger=logger,
                    )

            except Exception as e:
                broker_event(
                    f"Error trading on {account_name}: {e}",
                    level="error",
                    logger=logger,
                    exc=e,
                )
                traceback.print_exc()
                continue

        return success_count > 0


async def chaseGetHoldings(session, ticker=None):
    """Holdings from every account; raises when they cannot be read."""
    return await session["client"].get_holdings(ticker)


async def chaseTrade(session, side, qty, ticker, price):
    """Place the order through the session's browser client.

    True when Chase confirms the order, False when it definitively refuses.
    Anything else RAISES, including the 120s timeout around the whole order:
    a timeout after submit is not evidence the order failed, so it must not
    read as "not placed" and invite a duplicate.
    """
    return await session["client"].trade(side, qty, ticker, price)


async def get_chase_session():
    """One persistent browser client per process; it logs in lazily."""
    client = ChaseClient(
        username=os.getenv("CHASE_USER"),
        password=os.getenv("CHASE_PASS"),
        headless=headless_from_env(default=False),
    )
    broker_event("✓ Chase credentials loaded", logger=logger)
    return {"client": client}


async def chaseAuthenticate(session, progress=None):
    return await session["client"].authenticate("Chase", progress)
