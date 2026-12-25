"""A holdings read that cannot read one account raises (the contract in
brokers/holdings.py). Returning the accounts it could read would leave the
unread one looking empty, and the post-split sweep persists empty as
PROCESSING: the shares are treated as not arrived when nobody looked.

No network: every broker call below is answered by a fake.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from brokers import chase, fennel, firstrade, public, robinhood, schwab, sofi, tradier, webull
from brokers.base import APICache


class _Response:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or str(payload)

    def json(self) -> Any:
        return self._payload


def test_tradier_raises_when_one_account_cannot_be_read(monkeypatch):
    async def fake_get(url, headers=None, params=None):
        if "/accounts/A2/" in url:
            return _Response(500, text="upstream down")
        return _Response(200, {"positions": "null"})

    monkeypatch.setattr(tradier.http_client, "get", fake_get)
    session = {"token": "t", "account_ids": ["A1", "A2"]}
    with pytest.raises(RuntimeError, match="A2"):
        asyncio.run(tradier.tradierGetHoldings(session))


def test_tradier_account_with_no_positions_reads_as_empty(monkeypatch):
    """Tradier reports an empty account as {"positions": "null"}."""

    async def fake_get(url, headers=None, params=None):
        return _Response(200, {"positions": "null"})

    monkeypatch.setattr(tradier.http_client, "get", fake_get)
    holdings = asyncio.run(tradier.tradierGetHoldings({"token": "t", "account_ids": ["A1"]}))
    assert holdings == {"A1": []}


def test_schwab_raises_when_one_account_cannot_be_read():
    client = SimpleNamespace(
        Account=SimpleNamespace(Fields=SimpleNamespace(POSITIONS="positions")),
        get_account_numbers=lambda: _Response(
            200, [{"accountNumber": "111", "hashValue": "h1"}]
        ),
        get_account=lambda account_hash, fields=None: _Response(503, text="busy"),
    )
    with pytest.raises(RuntimeError, match="111"):
        asyncio.run(schwab.schwabGetHoldings(client))


def test_fennel_raises_when_one_account_cannot_be_read(monkeypatch):
    async def fake_post(url, headers=None, json=None, timeout=None):
        return _Response(500, text="nope")

    monkeypatch.setattr(fennel.http_client, "post", fake_post)
    with pytest.raises(RuntimeError, match="acct-A"):
        asyncio.run(
            fennel.fennelGetHoldings({"access_token": "t", "account_ids": ["acct-A"]})
        )


def test_public_raises_when_an_account_401s_and_no_fresh_token_is_had(monkeypatch):
    async def fake_get(url, headers=None):
        return _Response(401, text="expired")

    async def cached(session):
        return "cached"

    async def no_fresh_token(session):
        return None

    monkeypatch.setattr(public.http_client, "get", fake_get)
    monkeypatch.setattr(public, "_refresh_token_if_needed", cached)
    monkeypatch.setattr(public, "_fresh_token", no_fresh_token)
    session = {"access_token": "cached", "account_ids": ["P1"]}
    with pytest.raises(RuntimeError, match="P1"):
        asyncio.run(public.publicGetHoldings(session))


def test_webull_raises_when_one_account_cannot_be_read(monkeypatch):
    async def fake_request(method, uri, **kwargs):
        return _Response(500, text="nope")

    monkeypatch.setattr(webull, "_request", fake_request)
    session = {
        "profiles": [{"name": "main", "token": "t", "account_ids": ["W1"], "profile": {}}]
    }
    with pytest.raises(RuntimeError, match="W1"):
        asyncio.run(webull.webullGetHoldings(session))


def test_webull_raises_when_one_login_failed_to_initialize(monkeypatch):
    async def fake_request(method, uri, **kwargs):
        return _Response(200, [{"symbol": "TSLA", "quantity": "1"}])

    monkeypatch.setattr(webull, "_request", fake_request)
    session = {
        "profiles": [{"name": "main", "token": "t", "account_ids": ["W1"], "profile": {}}],
        "failed": {"second": "no verified token"},
    }
    with pytest.raises(RuntimeError, match="second"):
        asyncio.run(webull.webullGetHoldings(session))


def test_robinhood_raises_when_one_account_cannot_be_read(monkeypatch):
    async def accounts():
        return [{"account_number": "R1"}, {"account_number": "R2"}]

    async def collect(account, ticker):
        if account["account_number"] == "R2":
            raise ConnectionError("reset")
        return account["account_number"], []

    monkeypatch.setattr(robinhood, "_get_robinhood_accounts", accounts)
    monkeypatch.setattr(robinhood, "_collect_account_holdings", collect)
    with pytest.raises(RuntimeError, match="R2"):
        asyncio.run(robinhood.robinGetHoldings({"account_ids": ["R1", "R2"]}))


class _RobinhoodPage:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error")

    def json(self) -> Any:
        return self._payload


def _robinhood_pages(monkeypatch, *pages: _RobinhoodPage) -> None:
    """One account, R1, whose positions endpoint answers with `pages`."""
    replies = iter(pages)

    async def accounts():
        return [{"account_number": "R1"}]

    monkeypatch.setattr(robinhood, "_get_robinhood_accounts", accounts)
    monkeypatch.setattr(robinhood.RH_SESSION, "get", lambda url, params=None: next(replies))


def test_robinhood_raises_when_the_positions_request_fails(monkeypatch):
    """robin_stocks' own get_open_stock_positions returns [] here."""
    _robinhood_pages(monkeypatch, _RobinhoodPage(500))
    with pytest.raises(RuntimeError, match="R1"):
        asyncio.run(robinhood.robinGetHoldings({"account_ids": ["R1"]}))


def test_robinhood_raises_when_a_later_positions_page_fails(monkeypatch):
    """robin_stocks returns the pages it read so far here."""
    first = _RobinhoodPage(200, {"results": [], "next": "https://api.robinhood.com/positions/?cursor=2"})
    _robinhood_pages(monkeypatch, first, _RobinhoodPage(503))
    with pytest.raises(RuntimeError, match="R1"):
        asyncio.run(robinhood.robinGetHoldings({"account_ids": ["R1"]}))


def test_robinhood_account_with_no_positions_reads_as_empty(monkeypatch):
    _robinhood_pages(monkeypatch, _RobinhoodPage(200, {"results": [], "next": None}))
    assert asyncio.run(robinhood.robinGetHoldings({"account_ids": ["R1"]})) == {}


def _robinhood_site(monkeypatch, replies: dict[str, list[_RobinhoodPage]]) -> None:
    """Answer each Robinhood endpoint (matched by URL part) from its own queue."""

    def get(url, params=None):
        (part,) = [part for part in replies if part in url]
        return replies[part].pop(0)

    monkeypatch.setattr(robinhood, "api_cache", APICache())
    monkeypatch.setattr(robinhood.RH_SESSION, "get", get)


_ONE_POSITION = {
    "results": [{"instrument": "https://rh.test/instruments/i1/", "quantity": "5", "average_buy_price": "1"}],
    "next": None,
}


@pytest.mark.parametrize("failure", [_RobinhoodPage(429), _RobinhoodPage(200, {"results": []})])
def test_robinhood_account_list_failure_raises_and_is_not_remembered(monkeypatch, failure):
    """robin_stocks turns the failed request into an empty list, and an empty
    list was cached: every read for five minutes said nothing was held."""
    _robinhood_site(monkeypatch, {
        "/accounts/": [failure, _RobinhoodPage(200, {"results": [{"account_number": "R1"}], "next": None})],
        "/positions/": [_RobinhoodPage(200, {"results": [], "next": None})],
    })
    with pytest.raises((RuntimeError, requests.HTTPError)):
        asyncio.run(robinhood.robinGetHoldings({}))
    assert asyncio.run(robinhood.robinGetHoldings({})) == {}


@pytest.mark.parametrize("failure", [_RobinhoodPage(429), _RobinhoodPage(200, {"symbol": ""})])
def test_robinhood_instrument_failure_raises_and_is_not_remembered(monkeypatch, failure):
    """A position whose symbol cannot be read could be the one being swept."""

    async def prices(symbols):
        return {}

    monkeypatch.setattr(robinhood, "_get_latest_prices", prices)
    _robinhood_site(monkeypatch, {
        "/accounts/": [_RobinhoodPage(200, {"results": [{"account_number": "R1"}], "next": None})],
        "/positions/": [_RobinhoodPage(200, _ONE_POSITION), _RobinhoodPage(200, _ONE_POSITION)],
        "/instruments/": [failure, _RobinhoodPage(200, {"symbol": "ABCD"})],
    })
    with pytest.raises(RuntimeError, match="R1"):
        asyncio.run(robinhood.robinGetHoldings({}, "ABCD"))
    (position,) = asyncio.run(robinhood.robinGetHoldings({}, "ABCD"))["R1"]
    assert (position["symbol"], position["quantity"]) == ("ABCD", 5.0)


def test_blind_adapters_keep_empty_dispatch_accounts(monkeypatch):
    from types import SimpleNamespace
    from brokers import tastytrade

    class Accounts:
        account_numbers = ['A', 'B']

        def get_positions(self, account):
            return {'items': [{'symbol': 'XYZ', 'quantity': 2}] if account == 'A' else []}

    async def positions(session):
        return []

    async def accounts(session):
        return [SimpleNamespace(account_number='B', get_positions=positions)]

    monkeypatch.setattr(firstrade.ft_account, 'FTAccountData', lambda session: Accounts())
    monkeypatch.setattr(tastytrade.Account, 'get', accounts)
    assert asyncio.run(firstrade.firstradeGetHoldings(object(), 'XYZ'))['B'] == []
    assert asyncio.run(tastytrade.tastyGetHoldings(object(), 'XYZ')) == {'B': []}


def test_firstrade_raises_on_an_error_reply_to_the_positions_read(monkeypatch):
    """The SDK hands back the reply body whatever the HTTP status."""

    class _Accounts:
        account_numbers = ["F1"]

        def get_positions(self, account):
            return {"error": "Session expired", "items": []}

    monkeypatch.setattr(firstrade.ft_account, "FTAccountData", lambda session: _Accounts())
    with pytest.raises(RuntimeError, match="Session expired"):
        asyncio.run(firstrade.firstradeGetHoldings(object()))


def test_sofi_raises_when_one_account_cannot_be_read(monkeypatch):
    def fake_get(url, impersonate=None, headers=None, cookies=None):
        if url.endswith("/v1/json/accounts"):
            return _Response(200, [{"id": "1", "apexAccountId": "S1"}])
        return _Response(500)

    monkeypatch.setattr(sofi.curl_requests, "get", fake_get)
    session = {"_cached_cookies": {"SOFI_SESSION": "x"}}
    with pytest.raises(RuntimeError, match="S1"):
        asyncio.run(sofi.sofiGetHoldings(session))


def test_chase_raises_when_one_account_positions_call_fails(monkeypatch):
    client = chase.ChaseClient(username="u", password="p")

    async def failing_api(url, **kwargs):
        return {"error": "session expired"}

    monkeypatch.setattr(client, "_call_chase_api", failing_api)
    with pytest.raises(RuntimeError, match="session expired"):
        asyncio.run(client._fetch_holdings_json("9001"))
