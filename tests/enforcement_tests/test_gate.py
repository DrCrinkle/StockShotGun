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
    def __init__(self, settled: float = 10_000.0, observed: float = 0.0):
        self.settled = settled
        self.observed = observed

    def get_settled_cash(self, broker: str, account_id: str) -> float:
        return self.settled

    def get_day_trades_in_window(self, broker: str, account_id: str) -> int:
        return 0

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


def test_snapshot_older_than_a_completed_buy_is_refused(tmp_path):
    from enforcement import GateError
    from enforcement.account_checks import AccountSnapshot
    core = make_core(tmp_path)
    intent = _buy_intent(price=7.5, dry_run=False)
    target = intent.targets[0]
    proposal, _ = core.propose_order(intent, FakeProvider(settled=100), ref_price=7.5)
    stale = AccountSnapshot('OTHER', {target: (100, 0, 0)})
    token = proposal.legs[0].token
    decision, _ = core.gate_execute_leg(token, intent, target)
    core.record_leg_outcome(token=token, intent=intent, leg=target,
                            idempotency_key_value=decision.idempotency_key or '', result='ok', usd_amount=75)
    with pytest.raises(GateError, match='stale'):
        make_core(tmp_path).propose_order(replace(intent, ticker='OTHER'), stale, ref_price=7.5)


def test_concurrent_plans_cannot_reserve_the_same_cash_twice(tmp_path):
    from enforcement import GateError
    intent = _buy_intent(price=7.5, dry_run=False)
    provider = FakeProvider(settled=100)
    first, second = make_core(tmp_path), make_core(tmp_path)
    first.propose_order(intent, provider, ref_price=7.5)
    with pytest.raises(GateError, match='settled_cash'):
        second.propose_order(replace(intent, ticker='OTHER'), provider, ref_price=7.5)
    different = replace(intent, targets=(BrokerAccount('Robinhood', 'B'),))
    second.propose_order(different, provider, ref_price=7.5)


def test_missing_fill_identity_does_not_release_cash_on_halt_reset(core):
    from enforcement import GateError
    intent = _buy_intent(dry_run=False)
    target = intent.targets[0]
    provider = FakeProvider(settled=60)
    plan, _ = core.propose_order(intent, provider, ref_price=5)
    token = plan.legs[0].token
    decision, _ = core.gate_execute_leg(token, intent, target)
    core.record_leg_outcome(token=token, intent=intent, leg=target, result='ok',
                            idempotency_key_value=decision.idempotency_key, missing_fill_details=True)
    core.reset_halt('reviewed missing identity')
    with pytest.raises(GateError, match='insufficient_settled_cash'):
        core.propose_order(intent, provider, ref_price=5)


def test_working_buy_reserves_cash_for_its_account_until_terminal_fill(tmp_path):
    provider = FakeProvider(settled=100)
    intent = _buy_intent(price=7.5, dry_run=False)
    a = intent.targets[0]
    b = BrokerAccount(a.broker, 'acc2')
    core = make_core(tmp_path)
    plan, _ = core.propose_order(intent, provider, ref_price=7.5)
    token = plan.legs[0].token
    decision, _ = core.gate_execute_leg(token, intent, a)
    key = decision.idempotency_key or ''
    core.record_leg_outcome(token=token, intent=intent, leg=a, idempotency_key_value=key,
                            result='ok', broker_order_id=42, usd_amount=75)
    core.record_order_fills(key, a, (('part', 2, 7.50),), terminal=False)
    restarted = make_core(tmp_path)
    next_plan, result = restarted.propose_order(replace(intent, ticker='OTHER', targets=(a, b)),
                                               provider, ref_price=7.5)
    assert [leg.account_id for leg in next_plan.legs] == ['acc2']
    assert result.skipped_brokers == [(a.broker, a.account_id, 'insufficient_settled_cash:outstanding buys')]
    restarted.record_order_fills(key, a, (('part', 2, 7.50), ('rest', 8, 7.50)), terminal=True)
    restarted.propose_order(replace(intent, ticker='OTHER'), provider, ref_price=7.5)


def test_ttl_configuration_and_invalid_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('SSG_STATE_DIR', str(tmp_path))
    monkeypatch.setenv('SSG_PROPOSAL_TTL_S', '17')
    configured = EnforcementCore.from_default_paths()
    proposal, _ = configured.propose_order(_buy_intent(), FakeProvider(), ref_price=5)
    assert proposal.valid_until_ts - proposal.created_ts == 17
    for invalid in ('0', '-1', 'inf', 'nan', 'oops'):
        monkeypatch.setenv('SSG_PROPOSAL_TTL_S', invalid)
        with pytest.raises(Exception, match='SSG_PROPOSAL_TTL_S'):
            EnforcementCore.from_default_paths()


def test_error_history_is_independent_and_global_stop_survives_restart(tmp_path, monkeypatch):
    from enforcement import GateError
    monkeypatch.setenv('SSG_STATE_DIR', str(tmp_path))
    monkeypatch.setenv('SSG_CIRCUIT_THRESHOLD', '2')
    first = EnforcementCore.from_default_paths()
    other = EnforcementCore.from_default_paths()
    intent = _buy_intent(dry_run=False)
    leg = intent.targets[0]
    sibling = replace(intent, targets=(BrokerAccount('Other', 'B'),))
    waiting, _ = first.propose_order(sibling, FakeProvider(), ref_price=5)
    for core in (first, other):
        plan, _ = core.propose_order(intent, FakeProvider(), ref_price=5)
        token = plan.legs[0].token
        core.gate_execute_leg(token, intent, leg)
        core.record_leg_outcome(token=token, intent=intent, leg=leg, idempotency_key_value='key',
                                result='error', reason='broker_reported_failure')
    assert first.breaker.history(leg.broker)['last_error_ts'] is not None
    assert first.breaker.history('Other')['last_error_ts'] is None
    restarted = EnforcementCore.from_default_paths()
    with pytest.raises(GateError, match='halt'):
        restarted.propose_order(sibling, FakeProvider(), ref_price=5)
    with pytest.raises(GateError, match='halt'):
        restarted.gate_execute_leg(waiting.legs[0].token, sibling, sibling.targets[0])
    restarted.reset_halt('reviewed failures')
    other.propose_order(sibling, FakeProvider(), ref_price=5)
    assert restarted.audit.verify()[0]


@pytest.mark.parametrize('setting,price,equity', [('SSG_MAX_FILL_DEVIATION_PCT', 4.5, 100),
                                                   ('SSG_MAX_DRAWDOWN_PCT', 5, 90)])
def test_real_fill_observation_is_linked_once_and_trips_persistent_halt(
    core, tmp_path, monkeypatch, setting, price, equity
):
    from enforcement import GateError
    monkeypatch.setenv(setting, '5')
    intent = _buy_intent(dry_run=False)
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5)
    token = proposal.legs[0].token
    result, _ = core.gate_execute_leg(token, intent, intent.targets[0])
    fill = dict(execution_key=result.idempotency_key, fill_id='fill-1', price=price,
                quantity=3, quote=5, session_start_equity=100, equity=equity)
    with pytest.raises(GateError):
        core.record_fill(**fill)
    core.record_leg_outcome(token=token, intent=intent, leg=intent.targets[0],
                            idempotency_key_value=result.idempotency_key, result='ok', usd_amount=50)
    assert core.record_fill(**fill) is True
    assert core.record_fill(**fill) is False
    with pytest.raises(GateError, match='halt'):
        make_core(tmp_path).propose_order(intent, FakeProvider(), ref_price=5)
    assert core.audit.verify()[0]
    assert core.audit.sum_executed_usd_today() == 50  # no double charge on partial fills


def test_reconciliation_requires_measured_drift_and_recorded_reason(core):
    import json
    from enforcement import GateError
    intent = _buy_intent(dry_run=False)
    with pytest.raises(GateError):
        core.propose_order(intent, FakeProvider(observed=2), ref_price=5, force_reconcile=True)
    core.propose_order(intent, FakeProvider(observed=2), ref_price=5,
                       stored_qty_by_account={intent.targets[0]: 1}, force_reconcile=True,
                       reconcile_reason='verified corporate action')
    events = [json.loads(line) for line in core.audit.path.read_text().splitlines()]
    override, = [e for e in events if e['kind'] == 'reconcile_override']
    assert override['extra']['stored'] == 1 and override['extra']['observed'] == 2
    assert override['reason'] == 'verified corporate action'
    assert events.index(override) < next(i for i,e in enumerate(events) if e['kind']=='propose' and e['result']=='ok')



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


def test_withdrawn_proposal_frees_its_budget_and_cannot_execute(tmp_path):
    core = make_core(tmp_path)
    intent = _buy_intent(dry_run=False)
    proposal, _ = core.propose_order(intent, FakeProvider(settled=50), ref_price=5.0)
    assert core.proposal_store.live_commitments()

    core.proposal_store.withdraw(proposal.proposal_id)

    assert core.proposal_store.live_commitments() == {}
    with pytest.raises(TokenExpired):
        core.gate_execute_leg(proposal.legs[0].token, intent, intent.targets[0])
    core.propose_order(intent, FakeProvider(settled=50), ref_price=5.0)


def test_ticker_frozen_after_its_proposal_is_refused_at_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("SSG_MAX_DAILY_USD", "50")
    core = make_core(tmp_path)
    intent = _buy_intent(dry_run=False)
    proposal, _ = core.propose_order(intent, FakeProvider(), ref_price=5.0)
    monkeypatch.setenv("SSG_FROZEN_TICKERS", "TSLA")
    with pytest.raises(FrozenTicker):
        core.gate_execute_leg(proposal.legs[0].token, intent, intent.targets[0])
    assert list(core.audit.records())[-1]["reason"] == "frozen_ticker"
    # Nothing was sent, so the refused leg gives its $50 of daily budget back.
    core.propose_order(replace(intent, ticker="OTHER"), FakeProvider(), ref_price=5.0)


def test_circuit_breaker_opens_after_threshold(core: EnforcementCore):
    core.breaker.record_failure("Robinhood", "network")
    core.breaker.record_failure("Robinhood", "network")
    with pytest.raises(CircuitOpen):
        core.propose_order(_buy_intent(), FakeProvider(), ref_price=5.0)



def test_audit_chain_tamper_detected(core: EnforcementCore):
    core.propose_order(_buy_intent(), FakeProvider(), ref_price=5.0)
    raw = core.audit.path.read_text(encoding="utf-8")
    tampered = raw.replace('"kind":"propose"', '"kind":"PROPOSE"', 1)
    core.audit.path.write_text(tampered, encoding="utf-8")
    ok, _, msg = core.audit.verify()
    assert not ok
    assert msg is not None


