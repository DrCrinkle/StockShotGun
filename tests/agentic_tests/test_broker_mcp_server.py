from __future__ import annotations

import inspect
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from execution.in_process import ResolvedBroker, InProcessBroker, resolve_broker
from brokers import registry
from enforcement import (
    CircuitOpen,
    BrokerAccount,
    EnforcementCore,
    LiveOrderRequiresConfirmation,
    OrderIntent,
    OrderSide,
    idempotency_key,
)
from harness import fake_broker, make_core


class FakeProvider:
    def get_settled_cash(self, broker: str, account_id: str) -> float:
        return 10_000.0

    def get_day_trades_in_window(self, broker: str, account_id: str) -> int:
        return 0

    def get_observed_qty(self, broker: str, account_id: str, ticker: str) -> float:
        return 0.0


@pytest.fixture
def core(tmp_path: Path) -> EnforcementCore:
    return make_core(tmp_path)


def _fake_spec(name: str = "FakeBroker") -> tuple[ResolvedBroker, list[Any]]:
    """Build a spec whose trade_fn records calls instead of hitting an SDK.

    `account_scoped_trade=True` because these tests place legs at a REAL
    account id ("acc1") to exercise token gating / breaker semantics — they
    simulate an account-scoped broker (like Fennel post-ADR-0006-completion).
    `fake_trade` therefore accepts the `account_id` keyword `place_at_broker`
    passes whenever `account_scoped_trade` is True (real trade fns like
    `fennelTrade` take the same kwarg — see `brokers/fennel.py`). The
    account-blind dispatch guard (final-review C1) has its own tests below.
    """
    calls: list[Any] = []

    async def fake_trade(
        side: str, qty: float, ticker: str, price: float | None, account_id: str | None = None
    ) -> Any:
        calls.append(("trade", side, qty, ticker, price, account_id))
        return True

    async def fake_holdings(ticker: str | None = None) -> Any:
        calls.append(("holdings", ticker))
        return {ticker or "ALL": 0.0}

    spec = fake_broker(
        name, trade_fn=fake_trade, holdings_fn=fake_holdings, account_scoped_trade=True
    )
    return spec, calls


def test_dry_run_place_does_not_invoke_broker_sdk(core: EnforcementCore):
    spec, calls = _fake_spec()
    server = InProcessBroker(spec, core=core)
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="acc1",
            dry_run=True,
            confirmation_token="",
        )
    )
    assert result.ok
    assert result.dry_run
    assert result.idempotency_key
    assert calls == []  # dry-run never reaches the SDK


def test_live_place_without_token_blocked_before_sdk(core: EnforcementCore):
    spec, calls = _fake_spec()
    server = InProcessBroker(spec, core=core)
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="acc1",
            dry_run=False,
            confirmation_token="",
        )
    )
    assert not result.ok
    assert result.reason == LiveOrderRequiresConfirmation.reason
    assert calls == []  # SDK never reached


def test_live_place_with_valid_token_succeeds(core: EnforcementCore):
    spec, calls = _fake_spec()
    server = InProcessBroker(spec, core=core)
    intent = OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=10.0,
        targets=(BrokerAccount(spec.name, "acc1"),),
        price=5.0,
        dry_run=False,
    )
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    leg_token = proposal.legs[0].token
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="acc1",
            dry_run=False,
            confirmation_token=leg_token,
        )
    )
    assert result.ok
    assert result.dry_run is False
    assert calls and calls[0][0] == "trade"
    assert result.idempotency_key == idempotency_key(leg_token, spec.name, "acc1")


def test_health_check_returns_broker_metadata(core: EnforcementCore):
    spec, _ = _fake_spec()
    server = InProcessBroker(spec, core=core)
    h = asyncio.run(server.health_check())
    assert h["broker"] == spec.name
    assert h["ok"]
    assert h["breaker_open"] is False


# --------------------------------------------------------------------------
# Account-scoped dispatch guard (final-review C1). Every real registry spec
# is account-blind (`TradeFn` has no account param), so a leg addressed to a
# real (non-"primary") account id must FAIL LOUDLY per leg instead of being
# placed account-blind — for internally-fanning fns (Fennel) blind placement
# multiplies orders (N legs x N-account internal loop).
# --------------------------------------------------------------------------
def _account_blind_spec(name: str = "BlindBroker") -> tuple[ResolvedBroker, list[Any]]:
    """Like `_fake_spec` but WITHOUT `account_scoped_trade` — the shape of
    every account-blind registry broker."""
    calls: list[Any] = []

    async def fake_trade(side: str, qty: float, ticker: str, price: float | None) -> Any:
        calls.append(("trade", side, qty, ticker, price))
        return True

    async def fake_holdings(ticker: str | None = None) -> Any:
        return {ticker or "ALL": 0.0}

    spec = fake_broker(name, trade_fn=fake_trade, holdings_fn=fake_holdings)
    return spec, calls


def test_account_blind_spec_rejects_real_account_leg_before_sdk(
    core: EnforcementCore,
):
    spec, calls = _account_blind_spec()
    server = InProcessBroker(spec, core=core)
    intent = OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=10.0,
        targets=(BrokerAccount(spec.name, "ira"),),
        price=5.0,
        dry_run=False,
    )
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="ira",
            dry_run=False,
            confirmation_token=proposal.legs[0].token,
        )
    )
    assert not result.ok
    assert result.reason == "account_scoped_dispatch_unsupported"
    assert result.account_id == "ira"
    assert calls == []  # the SDK must never be reached


def test_account_blind_guard_applies_to_dry_run_for_rehearsal_parity(
    core: EnforcementCore,
):
    """Dry-run rehearsals must predict live behavior: a leg that would fail
    the guard live fails it in rehearsal too."""
    spec, calls = _account_blind_spec()
    server = InProcessBroker(spec, core=core)
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="ira",
            dry_run=True,
            confirmation_token="",
        )
    )
    assert not result.ok
    assert result.reason == "account_scoped_dispatch_unsupported"
    assert calls == []


def test_account_blind_spec_still_places_primary_leg(core: EnforcementCore):
    """The guard must NOT break today's single-account brokers: every
    discovery path assigns the "primary" placeholder, and those legs place
    normally."""
    spec, calls = _account_blind_spec()
    server = InProcessBroker(spec, core=core)
    intent = OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=10.0,
        targets=(BrokerAccount(spec.name, "primary"),),
        price=5.0,
        dry_run=False,
    )
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="primary",
            dry_run=False,
            confirmation_token=proposal.legs[0].token,
        )
    )
    assert result.ok
    assert calls and calls[0][0] == "trade"


def test_registry_specs_are_account_scoped_exactly_when_the_trade_fn_takes_an_account():
    """A registry broker is marked account-scoped exactly when its resolved
    trade fn accepts the `account_id` kwarg. Flipping the flag for a
    fn without the kwarg is a TypeError at dispatch; leaving it off for a fn
    that has it routes every account through the blind path; and
    multi_account without account_scoped_trade places N**2 live orders."""
    for spec in registry.BROKERS.values():
        broker_name = spec.name
        accepts_account_id = "account_id" in inspect.signature(
            resolve_broker(spec).trade_fn
        ).parameters
        assert spec.account_scoped_trade is accepts_account_id, (
            f"{broker_name}: account_scoped_trade={spec.account_scoped_trade} but its "
            f"trade fn {'accepts' if accepts_account_id else 'lacks'} account_id"
        )
        if spec.multi_account:
            assert spec.account_scoped_trade, broker_name


def test_broker_sdk_failure_trips_the_circuit_breaker(tmp_path: Path):
    core = make_core(tmp_path, threshold=1)

    async def boom(side, qty, ticker, price, account_id=None):
        raise RuntimeError("simulated SDK explosion")

    async def empty_holdings(ticker=None):
        return {}

    spec = fake_broker(
        "FlakyBroker",
        trade_fn=boom,
        holdings_fn=empty_holdings,
        # Places at "acc1" — see _fake_spec's note on account_scoped_trade.
        account_scoped_trade=True,
    )
    server = InProcessBroker(spec, core=core)
    intent = OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=10.0,
        targets=(BrokerAccount(spec.name, "acc1"),),
        price=5.0,
        dry_run=False,
    )
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    result = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="acc1",
            dry_run=False,
            confirmation_token=proposal.legs[0].token,
        )
    )
    assert not result.ok
    assert result.reason == "broker_sdk_failure"
    with pytest.raises(CircuitOpen):
        core.breaker.check(spec.name)


# --------------------------------------------------------------------------
# Broker-reported failure (2026-08-28). Brokers that catch their own SDK
# exceptions never raise, so `place_at_broker` used to discard the return
# value and record "placed" for an order that was never placed. SoFi
# documents True/False/None; an explicit False must fail the leg. `None`
# stays in the success path because the CLAUDE.md broker template returns
# None on success.
# --------------------------------------------------------------------------
def _returning_spec(value: Any, name: str = "ReturnBroker") -> ResolvedBroker:
    async def fake_trade(
        side: str, qty: float, ticker: str, price: float | None, account_id: str | None = None
    ) -> Any:
        return value

    async def fake_holdings(ticker: str | None = None) -> Any:
        return {}

    return fake_broker(
        name, trade_fn=fake_trade, holdings_fn=fake_holdings, account_scoped_trade=True
    )


def _place_live(core: EnforcementCore, spec: ResolvedBroker) -> Any:
    server = InProcessBroker(spec, core=core)
    intent = OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=10.0,
        targets=(BrokerAccount(spec.name, "acc1"),),
        price=5.0,
        dry_run=False,
    )
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    return asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="acc1",
            dry_run=False,
            confirmation_token=proposal.legs[0].token,
        )
    )


def test_trade_fn_returning_false_fails_the_leg(core: EnforcementCore):
    result = _place_live(core, _returning_spec(False))
    assert result.ok is False
    assert result.reason == "broker_reported_failure"
    assert "not placed" in result.detail


def test_trade_fn_returning_none_is_not_recorded_as_placed(core: EnforcementCore):
    # None is a broker that was skipped or bailed before sending (no session,
    # no token, no accounts). Recording it as placed put brokers that never
    # bought into the success count and the RSA ledger.
    result = _place_live(core, _returning_spec(None))
    assert result.ok is False
    assert result.reason == "broker_reported_failure"


def test_trade_fn_returning_true_succeeds(core: EnforcementCore):
    result = _place_live(core, _returning_spec(True))
    assert result.ok is True


def test_dry_run_leg_does_not_reset_the_breakers_error_streak(tmp_path: Path):
    # A dry-run leg reaches no broker, so recording it as a success wiped the
    # streak: two real failures, a rehearsal, and the third failure never
    # tripped a threshold-3 breaker.
    core = make_core(tmp_path, threshold=3)
    spec = _returning_spec(False, name="StreakBroker")
    server = InProcessBroker(spec, core=core)

    for _ in range(2):
        assert _place_live(core, spec).ok is False
    rehearsal = asyncio.run(
        server.place_at_broker(
            ticker="TSLA",
            qty=10.0,
            side="buy",
            price=5.0,
            account_id="acc1",
            dry_run=True,
            confirmation_token="",
        )
    )
    assert rehearsal.ok and rehearsal.dry_run
    assert _place_live(core, spec).ok is False

    with pytest.raises(CircuitOpen):
        core.breaker.check(spec.name)
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    dry_rows = [r for r in rows if r["kind"] == "execute" and r["dry_run"]]
    assert len(dry_rows) == 1  # the rehearsal still leaves its audit row
