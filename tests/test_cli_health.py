"""`health`: what each broker's readiness report says."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from cli.health import run_health
from harness import break_broker_modules


def _health(brokers):
    args = SimpleNamespace(broker=brokers)
    context = SimpleNamespace(output_format="json", mock_brokers=False)
    _, data = asyncio.run(run_health(args, None, context))
    return {item["broker"]: item for item in data["health"]}


def test_a_broker_whose_module_fails_to_load_is_reported_unavailable(monkeypatch):
    """`health` read the registry only, so a broker the engine could not run
    was READY (credentials present, a trade fn named), and one with a health
    hook in the broken module (Webull) crashed the whole command. Both are
    now not ready, with the load failure the engine holds them under."""
    break_broker_modules(monkeypatch, "Tradier", "Webull")
    monkeypatch.setenv("TRADIER_ACCESS_TOKEN", "not-a-token")

    by_broker = _health(["Tradier", "Webull", "Public"])

    for name in ("Tradier", "Webull"):
        item = by_broker[name]
        assert (item["ready"], item["has_trade"], item["has_holdings"]) == (False, False, False)
        assert item["unavailable"].startswith(
            f"{name} is unavailable: its broker module could not be loaded ("
        )
        assert f"import of brokers.{name.lower()} halted" in item["unavailable"]
    assert by_broker["Tradier"]["credentials_present"] is True
    assert by_broker["Public"]["unavailable"] is None
    assert by_broker["Public"]["has_trade"] is True
