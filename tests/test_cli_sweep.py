"""The `sweep` CLI handler's JSON `data` contract (`cli.sweep._run_sweep`).

Pins the envelope shape (top-level keys, per-result keys, summary keys), the
classification of the three holdings outcomes a broker can produce (shares
read, no session, read failed), the exit code when nothing could be read, and
`--from-trade` writing what it saw to the ledger.
"""

from __future__ import annotations

import argparse
import asyncio
from types import SimpleNamespace

import pytest

import cli.sweep as sweep_mod
from cli_runtime import CliRuntimeError, ExitCode
from rsa_domain.ledger import RsaStore

ENVELOPE_KEYS = {
    "mock",
    "ticker",
    "ratio",
    "pre_split_qty",
    "force",
    "trade_id",
    "selected_brokers",
    "results",
    "summary",
    "sellable",
}
RESULT_KEYS = {
    "broker",
    "account_id",
    "holdings_outcome",
    "status",
    "observed_qty",
    "expected_post_qty",
    "pre_split_qty",
    "profile",
    "details",
}
SUMMARY_KEYS = {
    "total_brokers_checked",
    "share_arrived",
    "processing",
    "fractional_pending",
    "awaiting_split",
    "ambiguous",
    "skipped",
    "error",
}


async def _arrived(ticker):
    return {"A1": [{"symbol": ticker, "quantity": 1}]}


async def _no_session(ticker):
    return None


async def _login_expired(ticker):
    raise RuntimeError("login expired")


@pytest.fixture
def brokers(monkeypatch):
    async def init(selected):
        return None

    monkeypatch.setattr(
        sweep_mod,
        "BROKER_FUNCTIONS",
        {
            "Fennel": {"holdings": _arrived},
            "Tradier": {"holdings": _no_session},
            "Public": {"holdings": _login_expired},
        },
    )
    monkeypatch.setattr(
        sweep_mod, "session_manager", SimpleNamespace(initialize_selected_sessions=init)
    )


def _ctx(mock=False):
    return SimpleNamespace(mock_brokers=mock, output_format="json")


def _args(db_path, **over):
    base = dict(
        ticker="areb",
        ratio="1:25",
        pre_qty=3,
        force=False,
        from_trade=None,
        broker=["Fennel", "Tradier", "Public"],
        db_path=str(db_path),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _sweep(args, mock=False):
    return asyncio.run(sweep_mod._run_sweep(args, argparse.ArgumentParser(prog="sweep"), _ctx(mock)))


def test_ad_hoc_sweep_envelope_and_classification(tmp_path, brokers):
    exit_code, data = _sweep(_args(tmp_path / "db.sqlite3"))

    assert exit_code == ExitCode.SUCCESS
    assert set(data) == ENVELOPE_KEYS
    assert data["ticker"] == "AREB"
    assert data["ratio"] == "1:25"
    assert data["pre_split_qty"] == 3
    assert data["trade_id"] is None
    assert data["selected_brokers"] == ["Fennel", "Tradier", "Public"]
    assert set(data["summary"]) == SUMMARY_KEYS
    for result in data["results"]:
        assert set(result) == RESULT_KEYS

    by_broker = {r["broker"]: r for r in data["results"]}
    fennel = by_broker["Fennel"]
    assert (fennel["account_id"], fennel["status"], fennel["observed_qty"]) == (
        "A1",
        "share_arrived",
        1.0,
    )
    assert fennel["expected_post_qty"] == 1
    assert fennel["holdings_outcome"] == "success"
    tradier = by_broker["Tradier"]
    assert (tradier["holdings_outcome"], tradier["status"]) == ("no_creds", "skipped")
    public = by_broker["Public"]
    assert (public["holdings_outcome"], public["status"]) == ("auth_fail", "error")
    assert public["details"].startswith("login expired")

    assert data["summary"]["total_brokers_checked"] == 3
    assert data["summary"]["share_arrived"] == 1
    assert data["summary"]["skipped"] == 1
    assert data["summary"]["error"] == 1
    assert [r["broker"] for r in data["sellable"]] == ["Fennel"]


def test_nothing_readable_exits_with_credential_missing(tmp_path, brokers):
    exit_code, data = _sweep(_args(tmp_path / "db.sqlite3", broker=["Tradier", "Public"]))
    assert exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert {r["status"] for r in data["results"]} == {"skipped", "error"}


def test_invalid_ratio_is_rejected(tmp_path, brokers):
    with pytest.raises(CliRuntimeError):
        _sweep(_args(tmp_path / "db.sqlite3", ratio="abc"))


def test_from_trade_sweeps_the_ledger_and_records_what_it_saw(tmp_path, brokers):
    db_path = tmp_path / "db.sqlite3"
    store = RsaStore(str(db_path))
    trade_id = store.create_trade("AREB", "1:25", expected_split_date="2026-01-01")
    position_id = store.add_position(trade_id, "Fennel", "A1", 3)
    store.close()

    exit_code, data = _sweep(
        _args(db_path, ticker=None, ratio=None, pre_qty=1, broker=None, from_trade=trade_id)
    )

    assert exit_code == ExitCode.SUCCESS
    assert set(data) == ENVELOPE_KEYS
    assert data["trade_id"] == trade_id
    assert (data["ticker"], data["ratio"], data["pre_split_qty"]) == ("AREB", "1:25", 3)
    assert data["selected_brokers"] == ["Fennel"]
    [result] = data["results"]
    assert (result["account_id"], result["status"]) == ("A1", "share_arrived")

    store = RsaStore(str(db_path))
    [position] = store.list_positions(trade_id)
    store.close()
    assert position["id"] == position_id
    assert position["status"] == "share_arrived"
    assert position["observed_qty"] == 1.0


def test_from_trade_sweeps_every_position_as_the_ledger_records_it(tmp_path, brokers):
    # A blind position ("primary": the broker fans out across its accounts
    # itself) reads every account's shares; the old account-keyed lookup never
    # matched it and silently recorded nothing. Different pre-split quantities
    # are swept per position (they used to be refused).
    db_path = tmp_path / "db.sqlite3"
    store = RsaStore(str(db_path))
    trade_id = store.create_trade("AREB", "1:25", expected_split_date="2026-01-01")
    blind = store.add_position(trade_id, "Fennel", "primary", 3)
    skipped = store.add_position(trade_id, "Tradier", "T1", 5)
    store.close()

    exit_code, data = _sweep(
        _args(db_path, ticker=None, ratio=None, broker=None, from_trade=trade_id)
    )

    assert exit_code == ExitCode.SUCCESS
    assert data["pre_split_qty"] is None
    assert [(r["account_id"], r["status"], r["pre_split_qty"]) for r in data["results"]] == [
        ("primary", "share_arrived", 3),
        ("T1", "skipped", 5),
    ]
    store = RsaStore(str(db_path))
    states = {p.id: p.status for p in store.load_trade(trade_id).positions}
    store.close()
    assert states == {blind: "share_arrived", skipped: None}


def test_a_mock_from_trade_sweep_records_nothing(tmp_path, monkeypatch):
    db_path = tmp_path / "db.sqlite3"
    store = RsaStore(str(db_path))
    trade_id = store.create_trade("AREB", "1:25")
    store.add_position(trade_id, "Fennel", "primary", 3)
    store.close()
    monkeypatch.setattr(sweep_mod, "BROKER_FUNCTIONS", {"Fennel": {"holdings": _arrived}})

    exit_code, data = _sweep(
        _args(db_path, ticker=None, ratio=None, broker=None, from_trade=trade_id), mock=True
    )

    assert exit_code == ExitCode.SUCCESS
    assert data["results"][0]["status"] == "share_arrived"
    store = RsaStore(str(db_path))
    assert store.conn.execute("SELECT COUNT(*) FROM sweep_history").fetchone()[0] == 0
    store.close()


def test_a_broker_without_a_holdings_function_is_reported_under_its_own_name(
    tmp_path, monkeypatch
):
    # The old fan-out built tasks only for brokers with a holdings function
    # and zipped the results against every selected broker (strict=False):
    # such a broker vanished from the output, and an exception surfacing from
    # the gather would have been labelled with the wrong broker's name.
    async def init(selected):
        return None

    monkeypatch.setattr(
        sweep_mod,
        "BROKER_FUNCTIONS",
        {
            "Chase": {"trade": None},  # registered, but no holdings function
            "Public": {"holdings": _login_expired},
            "Fennel": {"holdings": _arrived},
        },
    )
    monkeypatch.setattr(
        sweep_mod, "session_manager", SimpleNamespace(initialize_selected_sessions=init)
    )
    _, data = _sweep(_args(tmp_path / "db.sqlite3", broker=["Chase", "Public", "Fennel"]))

    by_broker = {r["broker"]: r for r in data["results"]}
    assert by_broker["Chase"]["status"] == "error"
    assert by_broker["Public"]["details"].startswith("login expired")
    assert (by_broker["Fennel"]["status"], by_broker["Fennel"]["account_id"]) == (
        "share_arrived",
        "A1",
    )


def test_from_trade_with_no_positions_is_invalid_args(tmp_path, brokers):
    db_path = tmp_path / "db.sqlite3"
    store = RsaStore(str(db_path))
    trade_id = store.create_trade("AREB", "1:25")
    store.close()
    with pytest.raises(CliRuntimeError) as excinfo:
        _sweep(_args(db_path, ticker=None, ratio=None, broker=None, from_trade=trade_id))
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS


def test_from_trade_with_a_ticker_is_rejected(tmp_path, brokers):
    with pytest.raises(CliRuntimeError):
        _sweep(_args(tmp_path / "db.sqlite3", from_trade=1))


def test_from_trade_for_a_missing_trade_is_invalid_args(tmp_path, brokers):
    with pytest.raises(CliRuntimeError) as excinfo:
        _sweep(
            _args(tmp_path / "db.sqlite3", ticker=None, ratio=None, broker=None, from_trade=99)
        )
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS


def test_mock_sweep_reads_no_broker(tmp_path, monkeypatch):
    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("mock sweep must not touch a broker")

    monkeypatch.setattr(
        sweep_mod,
        "BROKER_FUNCTIONS",
        {"Fennel": {"holdings": must_not_run}, "Public": {"holdings": must_not_run}},
    )
    monkeypatch.setattr(
        sweep_mod,
        "session_manager",
        SimpleNamespace(initialize_selected_sessions=must_not_run),
    )
    exit_code, data = _sweep(_args(tmp_path / "db.sqlite3", broker=["Fennel", "Public"]), mock=True)
    assert exit_code == ExitCode.SUCCESS
    assert data["mock"] is True
    assert {r["broker"] for r in data["results"]} == {"Fennel", "Public"}
