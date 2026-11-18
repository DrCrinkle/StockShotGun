"""The RSA application service (`rsa_domain.service.RsaService`): behaviour
both surfaces (CLI handlers, engine MCP tools) inherit from it."""

from __future__ import annotations

import asyncio
from datetime import date, datetime

import pytest

from rsa_domain.ledger import RsaStore
from rsa_domain.service import InvalidSplitRatio, RsaService, SignalSource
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


# ------------------------------------------------------------- sweep_trade
TODAY = date(2026, 7, 1)


def _ledger(db_path, ratio="1:25", expected="2026-06-01", positions=()):
    store = RsaStore(str(db_path))
    trade_id = store.create_trade("AREB", ratio, expected_split_date=expected)
    ids = [store.add_position(trade_id, broker, account, qty) for broker, account, qty in positions]
    store.close()
    return trade_id, ids


def _reader(holdings_by_broker, calls=None):
    async def read(broker, symbol):
        if calls is not None:
            calls.append((broker, symbol))
        value = holdings_by_broker[broker]
        if isinstance(value, Exception):
            raise value
        return value(symbol) if callable(value) else value

    return read


def _sweep_trade(db_path, trade_id, read, persist=False, brokers=None):
    return asyncio.run(
        RsaService(str(db_path)).sweep_trade(
            trade_id, read, today=TODAY, now=NOW, persist=persist, brokers=brokers
        )
    )


def test_each_position_reads_its_own_account_and_a_blind_one_reads_all(tmp_path):
    db = tmp_path / "db.sqlite3"
    trade_id, _ = _ledger(
        db,
        positions=[
            ("Fennel", "A1", 25),
            ("Fennel", "A9", 25),  # holds nothing
            ("TastyTrade", "primary", 50),  # blind: the broker fans out itself
        ],
    )
    calls: list = []
    read = _reader(
        {
            "Fennel": {"A1": [{"symbol": "AREB", "quantity": 1}]},
            "TastyTrade": {
                "t1": [{"symbol": "AREB", "quantity": 1}],
                "t2": [{"symbol": "AREB", "quantity": 1}],
            },
        },
        calls,
    )
    sweep = _sweep_trade(db, trade_id, read)

    got = [(r.account_id, r.observed_qty, r.status.value, r.pre_split_qty) for r in sweep.results]
    assert got == [
        ("A1", 1.0, "share_arrived", 25),
        ("A9", 0.0, "processing", 25),
        ("primary", 2.0, "share_arrived", 50),
    ]
    # One read per broker, however many positions it has.
    assert sorted(calls) == [("Fennel", "AREB"), ("TastyTrade", "AREB")]


def test_a_trade_sweep_finds_shares_under_the_temporary_symbol(tmp_path):
    db = tmp_path / "db.sqlite3"
    trade_id, _ = _ledger(db, positions=[("Fennel", "A1", 3)])
    read = _reader(
        {"Fennel": lambda s: {"A1": [{"symbol": s, "quantity": 1}]} if s == "AREBD" else {}}
    )
    [result] = _sweep_trade(db, trade_id, read).results
    assert (result.symbol, result.status.value) == ("AREBD", "share_arrived")


def test_ambiguity_is_settled_by_the_split_date_and_the_details_say_so(tmp_path):
    db = tmp_path / "db.sqlite3"
    trade_id, _ = _ledger(db, ratio="1:1", expected="2025-01-01", positions=[("Fennel", "A1", 4)])
    read = _reader({"Fennel": {"A1": [{"symbol": "AREB", "quantity": 4}]}})
    [result] = _sweep_trade(db, trade_id, read).results
    assert result.initial_status.value == "ambiguous"
    assert result.status.value == "share_arrived"
    assert result.details.startswith("Share arrived")


def test_persist_records_reads_and_never_overwrites_with_a_failed_one(tmp_path):
    db = tmp_path / "db.sqlite3"
    trade_id, (fennel, public, tradier) = _ledger(
        db, positions=[("Fennel", "A1", 3), ("Public", "P1", 3), ("Tradier", "T1", 3)]
    )
    first = _sweep_trade(
        db,
        trade_id,
        _reader(
            {
                "Fennel": {"A1": [{"symbol": "AREB", "quantity": 1}]},
                "Public": {"P1": [{"symbol": "AREB", "quantity": 3}]},
                "Tradier": None,  # no session: skipped
            }
        ),
        persist=True,
    )
    assert first.persisted_position_ids == [fennel, public]

    second = _sweep_trade(
        db,
        trade_id,
        _reader({"Fennel": RuntimeError("down"), "Public": RuntimeError("down"), "Tradier": None}),
        persist=True,
    )
    assert second.persisted_position_ids == []

    store = RsaStore(str(db))
    states = {p.id: p.status for p in store.load_trade(trade_id).positions}
    observed_at = {row["observed_at"] for row in store.conn.execute("SELECT observed_at FROM sweep_history")}
    store.close()
    assert states == {fennel: "share_arrived", public: "awaiting_split", tradier: None}
    assert observed_at == {NOW.isoformat()}


def test_brokers_narrow_the_positions_swept(tmp_path):
    db = tmp_path / "db.sqlite3"
    trade_id, _ = _ledger(db, positions=[("Fennel", "A1", 3), ("Public", "P1", 3)])
    read = _reader({"Public": {"P1": [{"symbol": "AREB", "quantity": 1}]}})
    sweep = _sweep_trade(db, trade_id, read, brokers=["Public"])
    assert [r.broker for r in sweep.results] == ["Public"]


def test_a_missing_trade_or_unreadable_ratio_raises(tmp_path):
    db = tmp_path / "db.sqlite3"
    with pytest.raises(LookupError):
        _sweep_trade(db, 404, _reader({}))
    trade_id, _ = _ledger(db, ratio="one-for-ten", positions=[("Fennel", "A1", 3)])
    with pytest.raises(InvalidSplitRatio):
        _sweep_trade(db, trade_id, _reader({"Fennel": {}}))


@pytest.mark.parametrize("action", ["dismiss_signal", "promote_signal", "dismiss_edgar_lead"])
def test_acting_on_a_missing_signal_raises_value_error(tmp_path, action):
    rsa = RsaService(str(tmp_path / "db.sqlite3"))
    args = (404, "reason", NOW) if action != "promote_signal" else (404, NOW)
    with pytest.raises(ValueError):
        getattr(rsa, action)(*args)
