"""The RSA application service (`rsa_domain.service.RsaService`): behaviour
both surfaces (CLI handlers, engine MCP tools) inherit from it."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from rsa_domain.service import RsaService, SignalSource
from rsa_domain.signals import nasdaq

NOW = datetime(2026, 7, 1, 12, 0, 0)


def test_default_scan_reads_nasdaq_then_finra_through_their_modules(tmp_path, monkeypatch):
    # The conftest blocks FINRA's network fetch on its module; the scan has to
    # look the function up at call time for that guard (and this patch) to hold.
    async def calendar(date_str=None):
        return {
            "data": {
                "rows": [{"symbol": "ABCD", "ratio": "1 : 25", "executionDate": "07/14/2026"}]
            }
        }

    monkeypatch.setattr(nasdaq, "fetch_splits_calendar", calendar)
    scan = asyncio.run(RsaService(str(tmp_path / "db.sqlite3")).scan_signals(NOW))

    assert scan.counts == {"new": 1, "seen": 0, "expired": 0}
    assert set(scan.errors) == {"finra_otc_daily_list"}
    assert scan.all_failed is False


def test_a_scan_where_every_source_failed_expires_nothing(tmp_path):
    rsa = RsaService(str(tmp_path / "db.sqlite3"))

    async def stale():
        return [
            nasdaq.CalendarSignal(
                ticker="OLDX", ratio="1:10", effective_date="2026-06-01", company="", raw={}
            )
        ]

    asyncio.run(rsa.scan_signals(datetime(2026, 5, 1), [SignalSource("nasdaq_calendar", stale)]))

    async def down():
        raise RuntimeError("down")

    scan = asyncio.run(rsa.scan_signals(NOW, [SignalSource("nasdaq_calendar", down)]))
    assert scan.all_failed
    assert scan.counts["expired"] == 0
    assert [row["ticker"] for row in rsa.list_signals("new")] == ["OLDX"]


@pytest.mark.parametrize("action", ["dismiss_signal", "promote_signal", "dismiss_edgar_lead"])
def test_acting_on_a_missing_signal_raises_value_error(tmp_path, action):
    rsa = RsaService(str(tmp_path / "db.sqlite3"))
    args = (404, "reason", NOW) if action != "promote_signal" else (404, NOW)
    with pytest.raises(ValueError):
        getattr(rsa, action)(*args)
