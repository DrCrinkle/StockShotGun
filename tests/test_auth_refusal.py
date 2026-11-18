"""What a broker does after refusing our auth: drop the dead credential, and
resend only what is safe to resend. No network: every call is answered by a
fake.
"""

from __future__ import annotations

import asyncio
from typing import Any

from brokers import public, sofi


class _Response:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


# --- SoFi: cached cookies ---------------------------------------------------


def test_sofi_forgets_cookies_it_refused_on_a_holdings_read(monkeypatch):
    def refused(url, impersonate=None, headers=None, cookies=None):
        return _Response(401)

    monkeypatch.setattr(sofi.curl_requests, "get", refused)
    session: dict[str, Any] = {"_cached_cookies": {"SOFI_SESSION": "dead"}}
    try:
        asyncio.run(sofi.sofiGetHoldings(session))
    except RuntimeError:
        pass
    assert "_cached_cookies" not in session


def test_sofi_forgets_refused_cookies_and_never_resends_the_order(monkeypatch):
    posts: list[str] = []

    def refused_post(url, impersonate=None, json=None, headers=None, cookies=None):
        posts.append(url)
        return _Response(401, text="unauthorized")

    def funded_accounts(url, impersonate=None, headers=None, cookies=None):
        return _Response(200, [{"accountId": "S1", "accountBuyingPower": 1000}])

    monkeypatch.setattr(sofi.curl_requests, "post", refused_post)
    monkeypatch.setattr(sofi.curl_requests, "get", funded_accounts)
    session: dict[str, Any] = {
        "_cached_cookies": {"SOFI_SESSION": "dead", "SOFI_CSRF_COOKIE": "csrf"}
    }

    assert asyncio.run(sofi.sofiTrade(session, "buy", 1, "AREB", 1.5)) is False
    assert len(posts) == 1
    assert "_cached_cookies" not in session


# --- Public: access token ---------------------------------------------------


def test_public_resends_a_refused_order_once_with_a_newly_minted_token(monkeypatch):
    sent: list[str] = []

    async def cached(session):
        return "cached-token"

    async def mint(api_secret):
        return "new-token"

    async def post(url, headers=None, json=None):
        sent.append(headers["Authorization"])
        return _Response(401 if len(sent) == 1 else 200, {})

    monkeypatch.setattr(public, "_refresh_token_if_needed", cached)
    monkeypatch.setattr(public, "_generate_access_token", mint)
    monkeypatch.setattr(public.http_client, "post", post)
    session = {"access_token": "cached-token", "account_ids": ["P1"]}

    assert asyncio.run(public.publicTrade(session, "buy", 1, "AREB", None)) is True
    assert sent == ["Bearer cached-token", "Bearer new-token"]
    assert session["access_token"] == "new-token"


def test_public_login_recovers_from_a_refused_cached_token(monkeypatch):
    """The cached token is valid by our clock but Public refuses it; the login
    mints a new one rather than reading the same token from the file again."""
    seen: list[str] = []

    async def mint(api_secret):
        return "new-token"

    async def get(url, headers=None):
        seen.append(headers["Authorization"])
        if headers["Authorization"] == "Bearer cached-token":
            return _Response(401)
        return _Response(200, {"accounts": [{"accountId": "P1"}]})

    monkeypatch.setattr(public, "_load_cached_token", lambda: "cached-token")
    monkeypatch.setattr(public, "_generate_access_token", mint)
    monkeypatch.setattr(public.http_client, "get", get)

    session = asyncio.run(public.get_public_session())
    assert session == {"access_token": "new-token", "account_ids": ["P1"]}
    assert seen == ["Bearer cached-token", "Bearer new-token"]
