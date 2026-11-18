from __future__ import annotations

import unittest

from brokers.chase import _chase_order_filled, _chase_status_is_terminal


class ChaseOrderFilledTest(unittest.TestCase):
    """A Chase order counts as a completed trade ONLY when it actually filled.

    Regression guard: previously ``_trade_impl`` incremented ``success_count``
    for any terminal-ish status, so a CANCELLED / OPEN / UNKNOWN order was
    reported as a successful sell — which makes the downstream sweep believe
    shares were sold when they were not.
    """

    def test_fully_executed_is_filled(self):
        self.assertTrue(_chase_order_filled("FULLY_EXECUTED"))

    def test_partially_executed_is_filled(self):
        self.assertTrue(_chase_order_filled("PARTIALLY_EXECUTED"))

    def test_cancelled_is_not_filled(self):
        self.assertFalse(_chase_order_filled("CANCELLED"))

    def test_open_unfilled_is_not_filled(self):
        self.assertFalse(_chase_order_filled("OPEN"))

    def test_unknown_status_is_not_filled(self):
        self.assertFalse(_chase_order_filled("UNKNOWN"))

    def test_none_status_is_not_filled(self):
        self.assertFalse(_chase_order_filled(None))


class ChaseStatusIsTerminalTest(unittest.TestCase):
    """Polling may stop only on a fill or a hard cancel. OPEN is NOT terminal —
    a freshly submitted order often passes through OPEN before it fills, so the
    poll must keep waiting rather than bail and report the leg unfilled (which
    would make the sweep retry and double-sell).
    """

    def test_open_is_not_terminal(self):
        self.assertFalse(_chase_status_is_terminal("OPEN"))

    def test_fully_executed_is_terminal(self):
        self.assertTrue(_chase_status_is_terminal("FULLY_EXECUTED"))

    def test_partially_executed_is_terminal(self):
        self.assertTrue(_chase_status_is_terminal("PARTIALLY_EXECUTED"))

    def test_cancelled_is_terminal(self):
        self.assertTrue(_chase_status_is_terminal("CANCELLED"))

    def test_unknown_and_none_are_not_terminal(self):
        self.assertFalse(_chase_status_is_terminal("UNKNOWN"))
        self.assertFalse(_chase_status_is_terminal(None))


def test_dry_run_env_never_reports_an_unplaced_order_as_placed(monkeypatch):
    """`DRY_RUN=true` used to make the live trade fn count every account as a
    success before submitting anything. The engine's dry-run is the only
    rehearsal; a live call that never submits reports False."""
    import asyncio

    from brokers import chase

    monkeypatch.setenv("DRY_RUN", "true")
    client = chase.ChaseClient(username="u", password="p")

    async def no_wait(*_args, **_kwargs):
        return None

    async def accounts():
        return ["9001"]

    async def api(url, method="POST", **_kwargs):
        if url.startswith(chase.QUOTE_URL):
            return {"askPriceAmount": 1.0, "bidPriceAmount": 0.99}
        if url in (chase.BUY_VALIDATE_URL, chase.SELL_VALIDATE_URL):
            return {"error": "validation refused"}
        return {}

    class _Page:
        async def get(self, _url):
            return None

    monkeypatch.setattr(client, "_ensure_authenticated", no_wait)
    monkeypatch.setattr(client, "_get_account_ids", accounts)
    monkeypatch.setattr(client, "_call_chase_api", api)
    monkeypatch.setattr(chase.asyncio, "sleep", no_wait)
    client._page = _Page()

    assert asyncio.run(client._trade_impl("buy", 1, "AREB", None)) is False


if __name__ == "__main__":
    unittest.main()
