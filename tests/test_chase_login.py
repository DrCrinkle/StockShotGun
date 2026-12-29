"""Chase: a login that never signs in must fail as a login, not as "no accounts".

Live on 2026-12-17 Chase did not recognize the fresh browser, asked for device
verification, and nobody approved the push. The client still printed
"Chase authenticated successfully" (the page title was "Sign in - chase.com"),
and the account-options call then came back 401 {"error":"unauthenticated"},
which surfaced as "No Chase accounts found". These tests replay those page
states with a scripted page instead of a browser.
"""

from __future__ import annotations

import asyncio

import pytest

from brokers import chase

_UNRECOGNIZED_DEVICE_TEXT = (
    "Get verified Step 1 of 2 We don't recognize this device. It looks like "
    "you're using a new device, or you changed its settings. Before you sign "
    "in, we need to confirm it's you. How should we get in touch? Tell us how "
    "I already have a code. Cancel Next"
)
_DASHBOARD_TEXT = "Accounts overview " + "Checking Savings Investments " * 20
_LOGIN_URL = "https://secure.chase.com/web/auth/?fromOrigin=https://secure.chase.com"
_VERIFY_URL = _LOGIN_URL + "#/logon/recognizeUser/simplerAuthOptions"


class _Element:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    async def click(self):
        if "signin" in self._selector or "submit" in self._selector:
            self._page.submitted()

    async def clear_input(self):
        return None

    async def send_keys(self, text):
        return None


class _ScriptedPage:
    """Answers the client's page reads from a small script of states."""

    def __init__(self, *, after_submit, dashboard, notify_option=False):
        self.url = _LOGIN_URL
        self._notify_option = notify_option
        self.title = "Sign in - chase.com"
        self.text = "Sign in Username Password"
        self._after_submit = after_submit
        self._dashboard = dashboard

    def submitted(self):
        self.url, self.title, self.text = self._after_submit

    async def get(self, url):
        if "dashboard" in url:
            _, self.title, self.text = self._dashboard
        self.url = url
        return self

    async def wait_for(self, selector=None, timeout=None):
        return None

    async def select(self, selector, timeout=None):
        return _Element(self, selector)

    async def find(self, text, best_match=False):
        return _Element(self, "signin")

    async def evaluate(self, js):
        if js == "window.location.href":
            return self.url
        if js == "document.title":
            return self.title
        if js == "document.readyState":
            return "complete"
        if "document.body?.innerText" in js:
            return self.text
        if self._notify_option and "send a notification" in js:
            return {"method": "radio", "tag": "INPUT"}
        if self._notify_option and "text === 'next'" in js:
            self.text = "Check your phone. We sent a notification to your phone."
            return True
        return None


class _Browser:
    def __init__(self, page):
        self._page = page

    async def get(self, url):
        return await self._page.get(url)

    async def stop(self):
        return None


async def _once(check_fn, timeout=120, interval=2):
    """poll_for_condition without the wait: the scripted page never changes."""
    try:
        return bool(await check_fn())
    except Exception:
        return False


@pytest.fixture
def scripted(monkeypatch):
    real_sleep = asyncio.sleep

    async def no_wait(_seconds=0, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    monkeypatch.setattr(chase, "poll_for_condition", _once)

    def build(*, after_submit, dashboard, notify_option=False):
        page = _ScriptedPage(
            after_submit=after_submit, dashboard=dashboard, notify_option=notify_option
        )

        async def create_browser(**kwargs):
            return _Browser(page)

        monkeypatch.setattr(chase, "create_browser", create_browser)
        return chase.ChaseClient(username="u", password="p", headless=True)

    return build


def test_unautomated_contact_chooser_fails_the_login_and_says_no_push_was_sent(scripted):
    """The 2026-12-17 page: "How should we get in touch? Tell us how", with no
    'Send a notification' option the code can click."""
    client = scripted(
        after_submit=(_VERIFY_URL, "Sign in - chase.com", _UNRECOGNIZED_DEVICE_TEXT),
        dashboard=(None, "Sign in - chase.com", "Loading"),
    )
    with pytest.raises(chase.ChaseLoginIncomplete, match="no push was sent"):
        asyncio.run(client._ensure_authenticated())
    assert client._is_authenticated is False
    assert client._browser is None


def test_unapproved_push_fails_the_login_and_asks_for_the_approval(scripted):
    client = scripted(
        after_submit=(_VERIFY_URL, "Sign in - chase.com", _UNRECOGNIZED_DEVICE_TEXT),
        dashboard=(None, "Sign in - chase.com", "Loading"),
        notify_option=True,
    )
    with pytest.raises(chase.ChaseLoginIncomplete, match="approve the Chase push"):
        asyncio.run(client._ensure_authenticated())
    assert client._is_authenticated is False


def test_a_dashboard_that_never_renders_fails_the_login(scripted):
    client = scripted(
        after_submit=(_LOGIN_URL + "#/dashboard", "Chase", _DASHBOARD_TEXT),
        dashboard=(None, "Sign in - chase.com", "Loading"),
    )
    with pytest.raises(chase.ChaseLoginIncomplete, match="did not reach the dashboard"):
        asyncio.run(client._ensure_authenticated())
    assert client._is_authenticated is False


def test_a_recognized_device_that_reaches_the_dashboard_signs_in(scripted):
    client = scripted(
        after_submit=(_LOGIN_URL + "#/dashboard", "Chase", _DASHBOARD_TEXT),
        dashboard=(None, "Chase Online - Overview", _DASHBOARD_TEXT),
    )
    asyncio.run(client._ensure_authenticated())
    assert client._is_authenticated is True


class _SignedOutClient(chase.ChaseClient):
    """Signed in as far as the client knows; Chase answers 401."""

    def __init__(self):
        super().__init__(username="u", password="p", headless=True)
        self._is_authenticated = True
        self._browser = object()
        self._page = _ScriptedPage(after_submit=(None, None, None), dashboard=(None, "", ""))
        self.calls = []

    async def _call_chase_api(self, url, method="POST", content_type="application/json", body=None):
        self.calls.append(url)
        return {"error": 401, "text": '{"error":"unauthenticated"}'}


def test_a_401_on_the_account_list_raises_with_its_status(scripted):
    client = _SignedOutClient()
    with pytest.raises(RuntimeError, match="401") as info:
        asyncio.run(client._get_account_ids())
    assert "unauthenticated" in str(info.value)


def test_holdings_report_the_401_rather_than_no_accounts(scripted):
    client = _SignedOutClient()
    with pytest.raises(RuntimeError) as info:
        asyncio.run(client.get_holdings())
    assert "401" in str(info.value)
    assert "No Chase accounts found" not in str(info.value)


def test_trade_with_an_unreadable_account_list_is_not_placed(scripted):
    client = _SignedOutClient()
    assert asyncio.run(client._trade_impl("buy", 1, "AREB", None)) is False
    assert client.calls == [chase.ACCOUNT_OPTIONS_URL]
