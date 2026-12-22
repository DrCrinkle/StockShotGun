from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path

import pytest

from enforcement import (
    BrokerAccount,
    CircuitOpen,
    DailyLimitExceeded,
    EnforcementCore,
    FrozenTicker,
    IntentMismatch,
    LiveOrderRequiresConfirmation,
    OrderIntent,
    OrderSide,
    PerOrderLimitExceeded,
    TokenAlreadyUsed,
    TokenExpired,
)
from enforcement.audit_log import AuditEntry
from harness import make_core


class FakeProvider:
    def __init__(self, settled: float = 10_000.0, day_trades: int = 0, observed: float = 0.0):
        self.settled = settled
        self.day_trades = day_trades
        self.observed = observed

    def get_settled_cash(self, broker: str, account_id: str) -> float:
        return self.settled

    def get_day_trades_in_window(self, broker: str, account_id: str) -> int:
        return self.day_trades

    def get_observed_qty(self, broker: str, account_id: str, ticker: str) -> float:
        return self.observed


@pytest.fixture
def core(tmp_path: Path) -> EnforcementCore:
    return make_core(tmp_path, threshold=2, proposal_ttl_seconds=5.0)


def _buy_intent(qty: float = 10.0, price: float | None = 5.0, dry_run: bool = True) -> OrderIntent:
    return OrderIntent(
        ticker="TSLA",
        side=OrderSide.BUY,
        qty=qty,
        targets=(BrokerAccount("Robinhood", "acc1"),),
        price=price,
        dry_run=dry_run,
    )


def test_propose_returns_per_leg_tokens(core: EnforcementCore):
    intent = _buy_intent()
    proposal, decision = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    assert proposal.proposal_id
    assert proposal.leg_count == 1
    leg = proposal.legs[0]
    assert leg.token
    assert decision.allowed is True


def test_intent_mismatch_between_propose_and_execute_is_rejected(core: EnforcementCore):
    proposed = _buy_intent(qty=10.0, dry_run=False)
    different = _buy_intent(qty=11.0, dry_run=False)
    proposal, _ = core.propose_order(proposed, FakeProvider(), ref_price=5.0)
    leg_token = proposal.legs[0].token
    with pytest.raises(IntentMismatch):
        core.gate_execute_leg(
            leg_token=leg_token,
            intent=different,
            leg=BrokerAccount("Robinhood", "acc1"),
        )


def test_token_is_single_use(core: EnforcementCore):
    intent = _buy_intent(dry_run=False)
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    leg = BrokerAccount("Robinhood", "acc1")
    leg_token = proposal.legs[0].token
    core.gate_execute_leg(leg_token=leg_token, intent=intent, leg=leg)
    with pytest.raises(TokenAlreadyUsed):
        core.gate_execute_leg(leg_token=leg_token, intent=intent, leg=leg)


def test_token_expires(core: EnforcementCore):
    core.proposal_ttl_seconds = 0.01
    intent = _buy_intent(dry_run=False)
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    time.sleep(0.05)
    with pytest.raises(TokenExpired):
        core.gate_execute_leg(
            leg_token=proposal.legs[0].token,
            intent=intent,
            leg=BrokerAccount("Robinhood", "acc1"),
        )


def test_live_order_without_token_rejected(core: EnforcementCore):
    intent = _buy_intent(dry_run=False)
    with pytest.raises(LiveOrderRequiresConfirmation):
        core.gate_execute_leg(
            leg_token="",
            intent=intent,
            leg=BrokerAccount("Robinhood", "acc1"),
        )


def test_per_order_limit_enforced(core: EnforcementCore, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SSG_MAX_ORDER_USD", "10")
    intent = _buy_intent(qty=10.0, price=5.0)
    with pytest.raises(PerOrderLimitExceeded):
        core.propose_order(intent, FakeProvider(), ref_price=5.0)


def test_daily_limit_enforced(core: EnforcementCore, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SSG_MAX_DAILY_USD", "200")
    core.audit.append(
        AuditEntry(
            ts="",
            kind="execute",
            dry_run=False,
            result="ok",
            extra={"usd_amount": 150.0},
        )
    )
    intent = _buy_intent(qty=20.0, price=5.0)
    with pytest.raises(DailyLimitExceeded):
        core.propose_order(intent, FakeProvider(), ref_price=5.0)


def test_daily_limit_counts_only_unexpired_live_proposals(
    core: EnforcementCore, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SSG_MAX_DAILY_USD", "50")
    intent = _buy_intent(dry_run=False)
    provider = FakeProvider()
    dry = _buy_intent()
    rehearsal, _ = core.propose_order(dry, provider, ref_price=5.0)
    core.gate_execute_leg(rehearsal.legs[0].token, dry, dry.targets[0])
    core.record_leg_outcome(
        token=rehearsal.legs[0].token, intent=dry, leg=dry.targets[0],
        idempotency_key_value="dry", result="ok", usd_amount=50.0,
    )
    core.propose_order(dry, provider, ref_price=5.0)
    pending, _ = core.propose_order(intent, provider, ref_price=5.0)
    for candidate in (intent, dry):
        with pytest.raises(DailyLimitExceeded):
            core.propose_order(candidate, provider, ref_price=5.0)
    monkeypatch.setattr(time, "time", lambda: pending.valid_until_ts)
    core.propose_order(intent, provider, ref_price=5.0)
    with pytest.raises(TokenExpired):
        core.gate_execute_leg(pending.legs[0].token, intent, intent.targets[0])


@pytest.mark.parametrize("reason", [None, "broker_sdk_failure", "broker_reported_failure"])
def test_daily_limit_tracks_each_leg_through_consumption_and_outcome(
    core: EnforcementCore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str | None
):
    monkeypatch.setenv("SSG_MAX_DAILY_USD", "100")
    intent = _buy_intent(dry_run=False)
    both = replace(intent, targets=(*intent.targets, BrokerAccount("Robinhood", "acc2")))
    provider = FakeProvider()
    proposal, _ = core.propose_order(both, provider, ref_price=5.0)
    token = proposal.legs[0].token
    sibling = make_core(tmp_path)
    decision, _ = sibling.gate_execute_leg(token, intent, intent.targets[0])
    # While the SDK call runs, expiry frees the unused sibling, not this leg.
    monkeypatch.setattr(time, "time", lambda: proposal.valid_until_ts + 1)
    with pytest.raises(DailyLimitExceeded):
        core.propose_order(both, provider, ref_price=5.0)
    sibling.record_leg_outcome(
        token=token, intent=intent, leg=intent.targets[0],
        idempotency_key_value=decision.idempotency_key or "",
        result="ok" if reason is None else "error", reason=reason, usd_amount=50.0,
    )
    if reason == "broker_reported_failure":
        core.propose_order(both, provider, ref_price=5.0)
    else:
        # Confirmed or ambiguous: exactly $50 remains committed, not $0 or $100.
        with pytest.raises(DailyLimitExceeded):
            core.propose_order(both, provider, ref_price=5.0)
        core.propose_order(intent, provider, ref_price=5.0)


@pytest.mark.asyncio
async def test_concurrent_proposals_cannot_share_daily_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SSG_MAX_DAILY_USD", "50")
    cores = [make_core(tmp_path) for _ in range(2)]

    def propose(core: EnforcementCore) -> bool:
        try:
            core.propose_order(_buy_intent(dry_run=False), FakeProvider(), ref_price=5.0)
        except DailyLimitExceeded:
            return False
        return True

    assert sorted(await asyncio.gather(*(asyncio.to_thread(propose, c) for c in cores))) == [False, True]
    assert cores[0].audit.verify() == (True, 2, None)


@pytest.mark.asyncio
async def test_concurrent_audit_writers_keep_one_chain(tmp_path: Path):
    writers = [make_core(tmp_path).audit for _ in range(4)]
    await asyncio.gather(*(
        asyncio.to_thread(writer.append, AuditEntry(ts="", kind="propose"))
        for writer in writers for _ in range(8)
    ))
    assert writers[0].verify() == (True, 32, None)


def test_frozen_ticker_rejected(core: EnforcementCore, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SSG_FROZEN_TICKERS", "TSLA,GME")
    with pytest.raises(FrozenTicker):
        core.propose_order(_buy_intent(), FakeProvider(), ref_price=5.0)


def test_circuit_breaker_opens_after_threshold(core: EnforcementCore):
    core.breaker.record_failure("Robinhood", "network")
    core.breaker.record_failure("Robinhood", "network")
    with pytest.raises(CircuitOpen):
        core.propose_order(_buy_intent(), FakeProvider(), ref_price=5.0)


def test_audit_chain_verifies(core: EnforcementCore):
    intent = _buy_intent()
    core.propose_order(intent, FakeProvider(), ref_price=5.0)
    core.propose_order(intent, FakeProvider(), ref_price=5.0)
    ok, count, msg = core.audit.verify()
    assert ok, msg
    assert count >= 2


def test_audit_chain_tamper_detected(core: EnforcementCore):
    core.propose_order(_buy_intent(), FakeProvider(), ref_price=5.0)
    raw = core.audit.path.read_text(encoding="utf-8")
    # Flip a single character inside the JSON payload to break the chain
    tampered = raw.replace('"kind":"propose"', '"kind":"PROPOSE"', 1)
    core.audit.path.write_text(tampered, encoding="utf-8")
    ok, _, msg = core.audit.verify()
    assert not ok
    assert msg is not None


def test_dry_run_does_not_require_token(core: EnforcementCore):
    intent = _buy_intent(dry_run=True)
    decision, _ = core.gate_execute_leg(
        leg_token="",
        intent=intent,
        leg=BrokerAccount("Robinhood", "acc1"),
    )
    assert decision.allowed
    assert decision.idempotency_key is not None
