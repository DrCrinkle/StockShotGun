"""`holdings` reads through the engine, so its JSON never carries credentials
(ISC-16) and an unattended run that needs a human still exits 7."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import interaction
from cli.common import Brokerage
from cli.holdings import run_holdings
from cli_runtime import CliRuntimeError, ExecutionContext, ExitCode
from execution.engine import ExecutionEngine, PermissiveAccountStatusProvider
from execution.in_process import InProcessBroker
from harness import fake_broker, make_core


def _brokerage(tmp_path, holdings_fn=None, **by_broker) -> Brokerage:
    """An engine running `Public` (`holdings_fn`) and any other brokers
    named with their holdings fns."""

    async def trade(side, qty, ticker, price):
        return True

    core = make_core(tmp_path)
    if holdings_fn is not None:
        by_broker = {"Public": holdings_fn, **by_broker}
    engine = ExecutionEngine(
        broker_servers={
            name: InProcessBroker(fake_broker(name, trade_fn=trade, holdings_fn=fn), core=core)
            for name, fn in by_broker.items()
        },
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )

    async def init_sessions(brokers):
        return None

    return Brokerage(engine=engine, init_sessions=init_sessions)


def _run(brokerage: Brokerage, brokers=("Public",), output_format="json"):
    args = SimpleNamespace(broker=list(brokers), ticker="KAPA")
    context = ExecutionContext(command="holdings", output_format=output_format)
    return asyncio.run(run_holdings(args, None, context, brokerage))


def _holding(qty):
    async def holdings(ticker=None):
        return {"A1": [{"symbol": "KAPA", "quantity": qty}]}

    return holdings


async def _unreadable(ticker=None):
    raise RuntimeError("login expired")


def test_holdings_json_has_credential_keys_stripped(tmp_path):
    async def holdings(ticker=None):
        return {"A1": [{"symbol": "KAPA", "quantity": 2, "access_token": "s3cret"}]}

    exit_code, data = _run(_brokerage(tmp_path, holdings))

    assert exit_code == ExitCode.SUCCESS
    assert data["broker"] == "Public"
    assert data["holdings"] == {"A1": [{"symbol": "KAPA", "quantity": 2}]}


def test_every_named_broker_is_read(tmp_path, capsys):
    """Only the first --broker used to be read; the rest were dropped."""
    brokerage = _brokerage(tmp_path, Public=_holding(2), Tradier=_holding(5))

    exit_code, data = _run(brokerage, ("Public", "Tradier"), output_format="text")

    assert exit_code == ExitCode.SUCCESS
    assert data["brokers"] == ["Public", "Tradier"]
    assert data["holdings"] == {
        "Public": {"A1": [{"symbol": "KAPA", "quantity": 2}]},
        "Tradier": {"A1": [{"symbol": "KAPA", "quantity": 5}]},
    }
    out = capsys.readouterr().out
    assert "=== Public ===" in out and "=== Tradier ===" in out


def test_one_unreadable_broker_fails_the_command_and_keeps_the_rest(tmp_path):
    brokerage = _brokerage(tmp_path, Public=_unreadable, Tradier=_holding(5))

    with pytest.raises(CliRuntimeError) as excinfo:
        _run(brokerage, ("Public", "Tradier"))

    assert excinfo.value.exit_code == ExitCode.AUTH_SESSION_FAILURE
    assert excinfo.value.details["failed_brokers"] == ["Public"]
    assert excinfo.value.details["holdings"] == {
        "Tradier": {"A1": [{"symbol": "KAPA", "quantity": 5}]}
    }


def test_a_read_that_needs_a_human_still_reaches_main_as_interaction_required(tmp_path):
    async def holdings(ticker=None):
        raise interaction.InteractionRequired("MFA code")

    with pytest.raises(interaction.InteractionRequired):
        _run(_brokerage(tmp_path, holdings))


def test_a_broker_name_that_is_not_enabled_is_refused_by_name(tmp_path):
    """The same check, and message, as every other command's `--broker`."""
    import argparse

    args = SimpleNamespace(broker=["Public", "DSPAC"], ticker="KAPA")
    context = ExecutionContext(command="holdings", output_format="json")
    with pytest.raises(CliRuntimeError) as excinfo:
        asyncio.run(
            run_holdings(
                args, argparse.ArgumentParser(prog="holdings"), context, _brokerage(tmp_path, _holding(1))
            )
        )
    assert excinfo.value.exit_code == ExitCode.INVALID_ARGS
    assert excinfo.value.message == "holdings: error: Invalid broker specified: DSPAC"


def test_a_failed_read_is_an_auth_session_failure(tmp_path):
    with pytest.raises(CliRuntimeError) as excinfo:
        _run(_brokerage(tmp_path, _unreadable))
    assert excinfo.value.exit_code == ExitCode.AUTH_SESSION_FAILURE
    assert excinfo.value.message == "Failed to fetch holdings for Public: login expired"
    assert excinfo.value.details == {"broker": "Public"}
