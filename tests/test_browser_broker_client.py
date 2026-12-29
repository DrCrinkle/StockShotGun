"""BrowserBrokerClient: the order timeout covers the order, not the login."""

from __future__ import annotations

import asyncio

from brokers.browser_utils import BrowserBrokerClient


class _SlowLogin(BrowserBrokerClient):
    TRADE_TIMEOUT_S = 0.05

    async def _authenticate(self) -> None:
        # A human answering a CAPTCHA takes longer than the order timeout.
        await asyncio.sleep(0.2)
        self._browser = object()
        self._is_authenticated = True

    async def _trade_impl(self, side, qty, ticker, price) -> bool:
        await self._ensure_authenticated()
        return True


def test_a_login_slower_than_the_order_timeout_does_not_time_the_order_out():
    client = _SlowLogin(username="u", password="p")
    assert asyncio.run(client.trade("buy", 1, "AREB", None)) is True
