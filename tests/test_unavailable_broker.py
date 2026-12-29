"""An enabled broker whose module fails to load is held by the engine as
unavailable, with its reason, never dropped.

Before, `resolve_enabled_brokers` swallowed the import failure, so the
engine ran without the broker while the registry (and so every default
broker selection, `configured_brokers` and `health`) still counted it: an
order naming it was refused as an unknown broker, stopping every other
broker's order with it. The flow-level cases (a default `trade`, `automate`
over two runs, a sell trigger) are in `test_cli_trade_golden.py` and
`test_automate_targets.py`, `health` in `test_cli_health.py`; these cover
the loader and the engine.
"""

from __future__ import annotations

import asyncio

from brokers import registry
from execution.engine import ExecutionEngine, resolve_enabled_brokers
from execution.in_process import BrokerUnavailable
from harness import break_broker_modules, fake_broker, make_core


def test_an_enabled_broker_whose_module_fails_to_load_is_held_with_its_reason(
    monkeypatch, tmp_path
):
    break_broker_modules(monkeypatch, "Tradier")

    loaded = resolve_enabled_brokers()
    assert list(loaded) == registry.enabled_names()
    assert isinstance(loaded["Tradier"], BrokerUnavailable)
    assert "import of brokers.tradier halted" in loaded["Tradier"].detail

    engine = ExecutionEngine.from_all_brokers(core=make_core(tmp_path))
    assert set(engine.broker_servers) == set(registry.enabled_names())
    # Tradier has a validate fn; unloaded, there is none to run.
    assert "Tradier" not in engine.validators
    assert engine.account_scoped("Tradier") is registry.BROKERS["Tradier"].account_scoped

    listed = asyncio.run(engine.list_brokers())
    assert listed["count"] == len(registry.enabled_names())
    tradier = next(b for b in listed["brokers"] if b["broker"] == "Tradier")
    assert tradier["ok"] is False
    assert tradier["reason"] == "broker_unavailable"
    assert tradier["error"] == (
        "Tradier is unavailable: its broker module could not be loaded "
        f"({loaded['Tradier'].detail})"
    )


def test_a_broker_whose_module_fails_to_load_still_counts_as_configured(monkeypatch):
    """What keeps `automate` owing it (retried next run) rather than
    releasing it: with credentials present, a login that cannot even import
    its module is a fault that may pass, not a broker with nothing to log
    in with."""
    from brokers.session_manager import session_manager
    from orders.shared_engine import configured_brokers

    break_broker_modules(monkeypatch, "Tradier")
    monkeypatch.setenv("TRADIER_ACCESS_TOKEN", "not-a-token")
    try:
        assert asyncio.run(configured_brokers(["Tradier"])) == {"Tradier"}
    finally:
        session_manager.cleanup()


def test_a_proposal_executed_after_its_broker_failed_to_load_fails_that_leg(tmp_path):
    """The agent CLI's execute may run in another process than its propose.
    If the broker loaded there but not here, the leg fails with the reason;
    the fan-out is not aborted and nothing is placed."""

    async def trade(side, qty, ticker, price):
        raise AssertionError("nothing may be placed")

    async def holdings(ticker=None):
        return {}

    core = make_core(tmp_path)
    from execution.engine import PermissiveAccountStatusProvider
    loaded = ExecutionEngine.from_brokers(
        {"Public": fake_broker("Public", trade_fn=trade, holdings_fn=holdings)}, core=core,
        provider=PermissiveAccountStatusProvider(),
    )
    proposal = asyncio.run(
        loaded.propose_order(ticker="KAPA", qty=1, price=1, side="buy", brokers=["Public"], dry_run=False)
    )

    unloaded = ExecutionEngine.from_brokers(
        {"Public": BrokerUnavailable("Public", "ImportError: no SDK")}, core=core
    )
    executed = asyncio.run(unloaded.execute_order(proposal_id=proposal["proposal_id"], dry_run=False))

    (leg,) = executed.legs
    assert (leg.ok, leg.reason) == (False, "broker_unavailable")
    assert leg.detail == "Public is unavailable: its broker module could not be loaded (ImportError: no SDK)"


def test_a_sweep_reads_a_broker_that_failed_to_load_as_an_error_with_its_reason(tmp_path):
    """Its position is an error naming the load failure, not
    `broker_not_registered` (the engine holds it), and the sweep goes on."""
    from agentic.router.rsa_tools import RsaTools
    from harness import seed_trade

    db = tmp_path / "automation.sqlite3"
    trade_id, _ = seed_trade(db, "KAPA", "1:10", [("Public", "a1", 50)])
    engine = ExecutionEngine.from_brokers(
        {"Public": BrokerUnavailable("Public", "ImportError: no SDK")}, core=make_core(tmp_path)
    )
    out = asyncio.run(RsaTools(engine, store_path=str(db)).run_sweep(trade_id))

    assert out["ok"]
    (position,) = out["classifications"]
    assert position["broker"] == "Public"
    assert position["resolved_status"] == "error"
    assert "Public is unavailable" in position["error"] and "ImportError: no SDK" in position["error"]
