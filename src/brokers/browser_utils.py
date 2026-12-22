"""Shared browser automation utilities for zendriver-based brokers."""

import json
import os
import asyncio
import logging

from zendriver import Browser

logger = logging.getLogger(__name__)
async def save_cookie_jar(browser, path, timeout: float = 15) -> None:
    """Persist a browser's cookies, readable by the owner only: the jar is a
    logged-in session."""
    await asyncio.wait_for(browser.cookies.save(str(path)), timeout=timeout)
    os.chmod(path, 0o600)



def headless_from_env(default: bool) -> bool:
    """HEADLESS=true/false; unset uses the broker's default (headed where CAPTCHAs are common)."""
    raw = os.getenv("HEADLESS")
    return default if raw is None else raw.lower() == "true"



async def create_browser(headless=None, user_agent=None, browser_args=None):
    """Create a zendriver browser instance with standard configuration.

    Args:
        headless: Run in headless mode. If None, reads HEADLESS env var (default true).
        user_agent: User agent override. Defaults to None, which keeps the
            browser's own self-consistent UA. Pass a string to override.
        browser_args: Additional browser arguments to pass through.

    Returns:
        Browser instance.
    """
    if headless is None:
        headless = headless_from_env(default=True)

    args = list(browser_args or [])
    if user_agent:
        args.append(f"--user-agent={user_agent}")

    browser_path = os.getenv("BROWSER_PATH", "/usr/bin/helium-browser")
    return await Browser.create(
        browser_args=args,
        headless=headless,
        browser_executable_path=browser_path,
    )


async def stop_browser(browser, log=None):
    """Stop a browser instance with proper cleanup.

    Handles CancelledError and other exceptions during shutdown.

    Args:
        browser: Browser instance to stop. No-op if None.
        log: Optional logger for debug messages on errors.
    """
    if not browser:
        return
    try:
        await asyncio.shield(browser.stop())
    except BaseException as e:
        if not isinstance(e, asyncio.CancelledError) and log:
            log.debug("Error stopping browser: %s", e, exc_info=e)


async def get_page_url(page) -> str:
    """Get current page URL via JS evaluation with property fallback.

    Uses evaluate("window.location.href") for real-time accuracy since
    page.url can return stale cached target info.
    """
    try:
        result = await page.evaluate("window.location.href")
        return result if isinstance(result, str) else (getattr(page, "url", None) or "")
    except (asyncio.TimeoutError, AttributeError, RuntimeError, TypeError):
        return getattr(page, "url", None) or ""


async def get_page_title(page) -> str:
    """Get current page title via JS evaluation with empty-string fallback."""
    try:
        result = await page.evaluate("document.title")
        return result if isinstance(result, str) else ""
    except (asyncio.TimeoutError, AttributeError, RuntimeError, TypeError):
        return ""


async def wait_for_ready_state(page, state="complete", timeout=10):
    """Wait for document.readyState to reach the target state.

    Args:
        page: Page to check.
        state: Target readyState ("loading", "interactive", "complete").
        timeout: Max seconds to wait.
    """
    states = ["loading", "interactive", "complete"]
    target = states.index(state)

    for _ in range(timeout * 4):  # Poll every 0.25s
        try:
            current = await page.evaluate("document.readyState")
            if current and states.index(current) >= target:
                return
        except (asyncio.TimeoutError, AttributeError, RuntimeError, TypeError, ValueError):
            pass
        await asyncio.sleep(0.25)


async def navigate_and_wait(page, url, timeout=10):
    """Navigate to a URL and wait for the page to fully load.

    Replaces the common pattern: page.get(url) + asyncio.sleep(2-3).
    Use only for standard page loads, NOT SPA hash-route navigations.

    Args:
        page: Page to navigate.
        url: Target URL.
        timeout: Max seconds to wait for readyState "complete".
    """
    await page.get(url)
    await wait_for_ready_state(page, timeout=timeout)


async def poll_for_condition(check_fn, timeout=120, interval=2):
    """Poll until an async condition is met or timeout expires.

    Args:
        check_fn: Async callable returning True when done.
        timeout: Max seconds to poll.
        interval: Seconds between checks.

    Returns:
        True if condition was met, False on timeout.
    """
    iterations = int(timeout / interval)
    for _ in range(iterations):
        try:
            if await check_fn():
                return True
        except Exception:
            pass
        await asyncio.sleep(interval)
    return False


async def trusted_click(element):
    """Click an element with real CDP mouse events (``isTrusted: true``).

    zendriver's ``Element.click()`` executes ``(el) => el.click()`` in page
    context, so the resulting DOM event carries ``isTrusted: false``. Its
    ``user_gesture=True`` flag only satisfies user-activation gating (popups,
    autoplay), not event trust. Anti-bot login flows check trust directly:
    SoFi's Auth0 page silently ignores the JS click and re-renders the form,
    which is indistinguishable from rejected credentials. A human clicking the
    same pre-filled form succeeds, which is what isolated this.

    ``mouse_click()`` dispatches mousePressed/mouseReleased through the CDP
    Input domain instead, exactly as a physical click does.

    Falls back to the JS click when the element has no resolvable on-screen
    position (offscreen, zero-sized, or headless layout quirks), since a JS
    click is still better than no click.

    Args:
        element: A zendriver Element.

    Returns:
        True if the trusted mouse path was used, False if it fell back.
    """
    try:
        await element.scroll_into_view()
    except Exception:  # scrolling is best-effort; position check decides
        pass

    try:
        if await element.get_position():
            await element.mouse_click()
            return True
        logger.debug("no on-screen position for %s; using JS click", element)
    except Exception as exc:
        logger.debug("trusted click failed (%s); using JS click", exc)

    await element.click()
    return False


async def fill_field(element, value):
    """Fill an input the way a person does, so framework validators accept it.

    ``Element.send_keys`` writes the value but does not fire the ``input`` /
    ``change`` / ``blur`` events that client-side validators subscribe to. The
    DOM then shows the right ``.value`` while the framework's own state still
    considers the field untouched and empty. SoFi's Auth0 login failed exactly
    this way: submit was refused and the password field cleared, which looks
    identical to rejected credentials (no error is rendered).

    So: focus with a trusted click, type, then dispatch the events explicitly.

    Args:
        element: A zendriver Element for the input.
        value: Text to enter.
    """
    await trusted_click(element)
    await element.send_keys(value)
    await element.apply(
        "(el) => {"
        "  el.dispatchEvent(new Event('input', {bubbles: true}));"
        "  el.dispatchEvent(new Event('change', {bubbles: true}));"
        "  el.dispatchEvent(new FocusEvent('blur', {bubbles: false}));"
        "}"
    )


# Consent banners are the one overlay that reliably sits on top of a login
# form: they render on a cold cookie jar, which is exactly the state a fresh
# automated login creates. Declining is listed first — it dismisses the banner
# just as well as accepting and sets the same consent cookie, so the banner
# stays gone on later runs.
CONSENT_DISMISS_SELECTORS = (
    "#onetrust-reject-all-handler",  # "Decline all optional"
    "#onetrust-accept-btn-handler",  # "Accept all"
)


def _click_blocker_js(selector: str) -> str:
    """JS that reports whether `selector` actually receives clicks at its centre.

    A descendant hit (a <span> inside the button) is the element the click would
    land on anyway, so it is not interception. An ancestor hit is left alone too:
    it shows up for legitimately styled wrappers and treating it as a block would
    refuse working logins.
    """
    return """(() => {
  const el = document.querySelector(%s);
  if (!el) return JSON.stringify({missing: true});
  const r = el.getBoundingClientRect();
  if (!r.width || !r.height) return JSON.stringify({missing: true});
  const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  if (!hit || hit === el || el.contains(hit) || hit.contains(el)) {
    return JSON.stringify({intercepted: false});
  }
  return JSON.stringify({intercepted: true, blocker: {
    tag: hit.tagName,
    id: hit.id || null,
    cls: (hit.className || '').toString().slice(0, 80),
    text: (hit.innerText || '').trim().slice(0, 80),
  }});
})()""" % json.dumps(selector)


async def describe_click_blocker(page, selector):
    """Describe whatever is covering `selector`, or None if the click would land.

    Fails open on every error path: a probe that cannot run must never be the
    reason a working login is refused.
    """
    try:
        raw = await page.evaluate(_click_blocker_js(selector))
    except Exception as exc:
        logger.debug("click-blocker probe failed for %s: %s", selector, exc)
        return None

    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        logger.debug("click-blocker probe returned non-JSON for %s", selector)
        return None

    if not isinstance(data, dict) or not data.get("intercepted"):
        return None
    blocker = data.get("blocker")
    return blocker if isinstance(blocker, dict) else {}


def format_click_blocker(blocker) -> str:
    """One-line description of a blocker for operator-facing error text."""
    if not blocker:
        return "an unidentified element"
    tag = str(blocker.get("tag") or "element").lower()
    ident = blocker.get("id") or blocker.get("cls") or ""
    text = (blocker.get("text") or "").strip()
    label = f"<{tag}{'#' + ident if ident else ''}>"
    return f"{label} {text!r}" if text else label


async def dismiss_consent_banner(page, selectors=CONSENT_DISMISS_SELECTORS, timeout=3):
    """Best-effort dismissal of a consent banner. Returns the selector clicked.

    Every failure mode is a fall-through rather than a raise: no banner is the
    normal case on a warm jar, and a banner we cannot dismiss is reported later
    by `describe_click_blocker` with the detail an operator needs.
    """
    for selector in selectors:
        try:
            element = await page.select(selector, timeout=timeout)
        except Exception:
            continue
        if element is None:
            continue
        try:
            await element.click()
        except Exception as exc:
            logger.debug("consent dismiss click failed for %s: %s", selector, exc)
            continue
        await asyncio.sleep(0.5)
        logger.debug("dismissed consent banner via %s", selector)
        return selector
    return None


class BrowserBrokerClient:
    """One persistent browser per process for a broker driven through its website.

    Subclasses implement ``_authenticate`` (start the browser, log in, set
    ``_page`` and ``_is_authenticated``) and ``_trade_impl``. The browser is
    created lazily on first use; ``_accounts`` caches account discovery for the
    life of the logged-in browser and is dropped with it.
    """

    # The order itself. The login runs before the clock starts: it can wait
    # minutes on a human (CAPTCHA, MFA), which says nothing about the order.
    TRADE_TIMEOUT_S = 120

    def __init__(self, username: str, password: str, headless: bool = True):
        self._username = username
        self._password = password
        self._headless = headless
        self._browser = None
        self._page = None
        self._accounts = None
        self._is_authenticated = False
        self._trade_lock = asyncio.Lock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._browser:
            await stop_browser(self._browser, log=logger)
        self._browser = None
        self._page = None
        self._accounts = None
        self._is_authenticated = False

    async def _authenticate(self) -> None:
        raise NotImplementedError

    async def _trade_impl(self, side, qty, ticker, price) -> bool:
        raise NotImplementedError

    async def _ensure_authenticated(self) -> None:
        if not self._is_authenticated or not self._browser:
            await self._authenticate()

    async def trade(self, side, qty, ticker, price) -> bool:
        # One browser can drive one order at a time. The lock is taken outside
        # the timeout so queued orders do not time out while they wait.
        async with self._trade_lock:
            from .errors import BrokerLoginFailed
            try:
                await self._ensure_authenticated()
            except Exception as exc:
                # No order code ran. A later timeout inside _trade_impl is different.
                raise BrokerLoginFailed(type(self).__name__, exc) from exc
            return await asyncio.wait_for(
                self._trade_impl(side, qty, ticker, price), timeout=self.TRADE_TIMEOUT_S
            )

    async def authenticate(self, name: str, progress=None) -> tuple[bool, str]:
        """Log in now so later calls reuse the browser: ``(ok, message)``."""
        if self._is_authenticated:
            return True, ""
        if progress:
            progress(f"Authenticating {name}...")
        try:
            await self._ensure_authenticated()
        except Exception as exc:
            return False, f"{name} auth failed: {exc}"
        return True, ""
