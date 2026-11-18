"""The `sweep` CLI handler's JSON `data` contract (`cli.sweep.run_sweep`).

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
from cli.common import Brokerage
from cli_runtime import CliRuntimeError, ExitCode
from engine_fake import FakeEngine
from execution.engine import UnknownBroker
from harness import seed_trade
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


ARRIVED = {"A1": [{"symbol": "AREB", "quantity": 1}]}
NO_SESSION = None


def _login_expired():
    return RuntimeError("login expired")


def _engine(**holdings_by_broker) -> FakeEngine:
    """A broker's holdings: shares, None (no session), or an exception its
    read raises. A broker the engine does not run is `UnknownBroker`."""
    return FakeEngine(holdings=holdings_by_broker)


def _three_brokers() -> FakeEngine:
    return _engine(Fennel=ARRIVED, Tradier=NO_SESSION, Public=_login_expired())


@pytest.fixture
def brokers():
    """The three brokers `_args` selects; `_sweep` reads them by default."""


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


async def _no_sessions(brokers):
    return None


def _sweep(args, mock=False, engine=None):
    """Run the handler against `engine` (the three brokers by default); a
    mock run gets the `--mock-brokers` brokerage the command builds."""
    if engine is None and not mock:
        engine = _three_brokers()
    brokerage = None if engine is None else Brokerage(engine=engine, init_sessions=_no_sessions)
    return asyncio.run(
        sweep_mod.run_sweep(args, argparse.ArgumentParser(prog="sweep"), _ctx(mock), brokerage)
    )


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


def test_nothing_read_because_a_read_failed_is_a_read_failure(tmp_path, brokers):
    exit_code, data = _sweep(_args(tmp_path / "db.sqlite3", broker=["Tradier", "Public"]))
    assert exit_code == ExitCode.AUTH_SESSION_FAILURE
    assert {r["status"] for r in data["results"]} == {"skipped", "error"}


def test_nothing_read_because_nothing_is_configured_is_credential_missing(tmp_path, brokers):
    exit_code, data = _sweep(_args(tmp_path / "db.sqlite3", broker=["Tradier"]))
    assert exit_code == ExitCode.CONFIG_CREDENTIAL_MISSING
    assert {r["status"] for r in data["results"]} == {"skipped"}


def test_invalid_ratio_is_rejected(tmp_path, brokers):
    with pytest.raises(CliRuntimeError):
        _sweep(_args(tmp_path / "db.sqlite3", ratio="abc"))


def test_from_trade_sweeps_the_ledger_and_records_what_it_saw(tmp_path, brokers):
    db_path = tmp_path / "db.sqlite3"
    trade_id, (position_id,) = seed_trade(
        db_path, "AREB", "1:25", [("Fennel", "A1", 3)], expected_split_date="2026-01-01"
    )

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
    trade_id, (blind, skipped) = seed_trade(
        db_path,
        "AREB",
        "1:25",
        [("Fennel", "primary", 3), ("Tradier", "T1", 5)],
        expected_split_date="2026-01-01",
    )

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


def test_a_mock_from_trade_sweep_records_nothing(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    trade_id, _ = seed_trade(db_path, "AREB", "1:25", [("Fennel", "primary", 3)])

    exit_code, data = _sweep(
        _args(db_path, ticker=None, ratio=None, broker=None, from_trade=trade_id), mock=True
    )

    assert exit_code == ExitCode.SUCCESS
    assert data["results"][0]["status"] == "share_arrived"
    store = RsaStore(str(db_path))
    assert store.conn.execute("SELECT COUNT(*) FROM sweep_history").fetchone()[0] == 0
    store.close()


def test_a_broker_the_reader_cannot_read_is_reported_under_its_own_name(tmp_path):
    # The old fan-out built tasks only for brokers with a holdings function
    # and zipped the results against every selected broker (strict=False):
    # such a broker vanished from the output, and an exception surfacing from
    # the gather would have been labelled with the wrong broker's name.
    engine = _engine(Chase=UnknownBroker("Chase"), Public=_login_expired(), Fennel=ARRIVED)
    _, data = _sweep(
        _args(tmp_path / "db.sqlite3", broker=["Chase", "Public", "Fennel"]), engine=engine
    )

    by_broker = {r["broker"]: r for r in data["results"]}
    assert by_broker["Chase"]["status"] == "error"
    assert by_broker["Public"]["details"].startswith("login expired")
    assert (by_broker["Fennel"]["status"], by_broker["Fennel"]["account_id"]) == (
        "share_arrived",
        "A1",
    )


def test_from_trade_with_no_positions_is_invalid_args(tmp_path, brokers):
    db_path = tmp_path / "db.sqlite3"
    trade_id, _ = seed_trade(db_path, "AREB", "1:25", [])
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

    monkeypatch.setattr("cli.common.get_engine", must_not_run)
    monkeypatch.setattr("cli.common.init_live_sessions", must_not_run)
    exit_code, data = _sweep(_args(tmp_path / "db.sqlite3", broker=["Fennel", "Public"]), mock=True)
    assert exit_code == ExitCode.SUCCESS
    assert data["mock"] is True
    assert {r["broker"] for r in data["results"]} == {"Fennel", "Public"}


def test_from_trade_sweeps_the_rest_when_a_position_is_at_a_broker_no_longer_enabled(tmp_path):
    """The ninth audit's probe, live in the real ledger (DSPAC was removed
    2026-11-15 with positions still recorded): with no `--broker`, the
    ledger's broker names were checked against the enabled brokers and one
    removed broker refused the whole sweep (exit 2). The ledger's names now
    go to the reader unchecked, so that position is reported on its own, as
    the router's `run_sweep` reports it, and the rest sweep. Exit policy is
    unchanged: non-zero only when nothing at all was read."""
    db_path = tmp_path / "db.sqlite3"
    trade_id, _ = seed_trade(db_path, "AREB", "1:25", [("Fennel", "primary", 3), ("DSPAC", "primary", 3)])
    engine = _engine(Fennel=ARRIVED, DSPAC=UnknownBroker("DSPAC"))

    exit_code, data = _sweep(
        _args(db_path, ticker=None, ratio=None, broker=None, from_trade=trade_id), engine=engine
    )

    assert exit_code == ExitCode.SUCCESS
    assert data["selected_brokers"] == ["DSPAC", "Fennel"]
    by_broker = {r["broker"]: r for r in data["results"]}
    assert by_broker["Fennel"]["status"] == "share_arrived"
    assert by_broker["DSPAC"]["status"] == "error"
    assert "broker_not_registered" in by_broker["DSPAC"]["details"]


def test_from_trade_still_refuses_a_broker_name_the_operator_mistyped(tmp_path):
    db_path = tmp_path / "db.sqlite3"
    trade_id, _ = seed_trade(db_path, "AREB", "1:25", [("Fennel", "primary", 3)])

    with pytest.raises(CliRuntimeError) as refused:
        _sweep(
            _args(db_path, ticker=None, ratio=None, broker=["Fenel"], from_trade=trade_id),
            engine=_engine(Fennel=ARRIVED),
        )

    assert refused.value.exit_code == ExitCode.INVALID_ARGS
    assert "Invalid broker specified: Fenel" in str(refused.value)
