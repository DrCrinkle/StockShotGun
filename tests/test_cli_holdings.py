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
from execution.in_process import BrokerMCPSpec, InProcessBroker
from harness import make_core


def _brokerage(tmp_path, holdings_fn) -> Brokerage:
    async def trade(side, qty, ticker, price):
        return True

    core = make_core(tmp_path)
    spec = BrokerMCPSpec(name="Public", trade_fn=trade, holdings_fn=holdings_fn)
    engine = ExecutionEngine(
        broker_servers={"Public": InProcessBroker(spec, core=core)},
        core=core,
        provider=PermissiveAccountStatusProvider(),
    )

    async def init_sessions(brokers):
        return None

    return Brokerage(engine=engine, init_sessions=init_sessions)


def _run(brokerage: Brokerage):
    args = SimpleNamespace(broker=["Public"], ticker="KAPA")
    context = ExecutionContext(command="holdings", output_format="json")
    return asyncio.run(run_holdings(args, None, context, brokerage))


def test_holdings_json_has_credential_keys_stripped(tmp_path):
    async def holdings(ticker=None):
        return {"A1": [{"symbol": "KAPA", "quantity": 2, "access_token": "s3cret"}]}

    exit_code, data = _run(_brokerage(tmp_path, holdings))

    assert exit_code == ExitCode.SUCCESS
    assert data["holdings"] == {"A1": [{"symbol": "KAPA", "quantity": 2}]}


def test_a_read_that_needs_a_human_still_reaches_main_as_interaction_required(tmp_path):
    async def holdings(ticker=None):
        raise interaction.InteractionRequired("MFA code")

    with pytest.raises(interaction.InteractionRequired):
        _run(_brokerage(tmp_path, holdings))


def test_a_failed_read_is_an_auth_session_failure(tmp_path):
    async def holdings(ticker=None):
        raise RuntimeError("login expired")

    with pytest.raises(CliRuntimeError) as excinfo:
        _run(_brokerage(tmp_path, holdings))
    assert excinfo.value.exit_code == ExitCode.AUTH_SESSION_FAILURE
