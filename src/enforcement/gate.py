from __future__ import annotations

import settings
from dataclasses import dataclass, replace

from enforcement.account_checks import (
    DEFAULT_RECONCILIATION_EPSILON,
    check_reconciliation,
    filter_eligible_accounts,
)
from enforcement import safety_settings
from enforcement.audit_log import AuditEntry, AuditLog
from enforcement.circuit_breaker import CircuitBreaker
from enforcement.errors import (
    GateError,
    LiveOrderRequiresConfirmation,
)
from enforcement.freeze import check_freeze
from enforcement.intent import idempotency_key, intent_hash
from enforcement.limits import (
    check_daily_limit,
    check_per_order_limit,
    estimate_usd,
    leg_usd,
)
from enforcement.propose_execute import (
    ProposalStore,
    propose_fanout as _propose_fanout,
)
from enforcement.types import (
    AccountStatusProvider,
    BrokerAccount,
    GateDecision,
    LegProposal,
    OrderIntent,
    Proposal,
)


@dataclass
class EnforcementCore:
    """Composition root for the enforcement library.

    A single instance is shared across CLI, TUI, and the router MCP. Per-broker
    MCPs construct their own instance bound to the same SQLite/audit paths so
    they can independently re-validate (defense in depth).
    """

    proposal_store: ProposalStore
    audit: AuditLog
    breaker: CircuitBreaker
    proposal_ttl_seconds: float
    reconciliation_epsilon: float = DEFAULT_RECONCILIATION_EPSILON
    require_fill_lookup: bool = True

    @classmethod
    def from_default_paths(cls) -> "EnforcementCore":
        safety_settings.check_all()
        d = settings.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        return cls(
            proposal_store=ProposalStore(d / "proposals.sqlite"),
            audit=AuditLog(settings.audit_log_path()),
            breaker=CircuitBreaker(),
            proposal_ttl_seconds=safety_settings.proposal_ttl_seconds(),
            reconciliation_epsilon=safety_settings.reconciliation_epsilon(),
        )

    def _require_running(self) -> None:
        self.audit.require_intact()
        reason, _ = self.audit.risk_state()
        if reason:
            raise GateError(f'Global trading halt: {reason}; operator review required')

    def reset_halt(self, reason: str) -> None:
        if not reason.strip():
            raise GateError('A review reason is required')
        with self.audit.serialized():
            self.audit.require_intact()
            self.audit.append(AuditEntry(ts='', kind='operator_reset', dry_run=False, reason=reason.strip()))
            self.breaker.reset_all()

    def record_fill(self, *, execution_key: str, fill_id: str, price: float, quantity: float,
                    quote: float | None = None, session_start_equity: float | None = None,
                    equity: float | None = None) -> bool:
        """Record confirmed execution evidence. Acceptance alone never generates a fill."""
        import math

        if not execution_key or not fill_id.strip() or not all(
            math.isfinite(n) and n > 0 for n in (price, quantity)
        ) or any(n is not None and (not math.isfinite(n) or n <= 0) for n in (quote, session_start_equity)) \
                or (equity is not None and not math.isfinite(equity)):
            raise GateError('Invalid fill observation')
        with self.audit.serialized():
            self.audit.require_intact()
            accepted = None
            filled = 0.0
            for event in self.audit.records():
                extra = event.get('extra', {})
                if event['dry_run'] or extra.get('idempotency_key') != execution_key:
                    continue
                if event['kind'] == 'execute' and event['result'] == 'ok':
                    accepted = event
                elif event['kind'] == 'fill':
                    if extra['fill_id'] == fill_id:
                        if (price, quantity) != (extra['price'], extra['qty']):
                            raise GateError('Conflicting fill replay')
                        return False
                    filled += extra['qty']
            if accepted is None or filled + quantity > accepted['extra']['qty'] + 1e-12:
                raise GateError('Fill does not match an accepted order quantity')
            deviation = abs(price - quote) * 100 / quote if quote is not None else None
            drawdown = ((session_start_equity - equity) * 100 / session_start_equity
                        if session_start_equity is not None and equity is not None else None)
            limit = safety_settings.trip_percentage('SSG_MAX_FILL_DEVIATION_PCT')
            loss = safety_settings.trip_percentage('SSG_MAX_DRAWDOWN_PCT')
            halt = None
            if limit is not None and (deviation is None or deviation > limit):
                halt = 'missing_fill_reference' if deviation is None else 'fill_deviation'
            elif loss is not None and (drawdown is None or drawdown > loss):
                halt = 'missing_equity_reference' if drawdown is None else 'session_drawdown'
            self.audit.append(AuditEntry(
                ts='', kind='fill', dry_run=False, broker=accepted['broker'],
                account_id=accepted['account_id'], intent_hash=accepted.get('intent_hash'),
                extra={'idempotency_key': execution_key, 'fill_id': fill_id, 'price': price,
                       'qty': quantity, 'quote': quote, 'deviation_pct': deviation,
                       'drawdown_pct': drawdown, 'halt': halt},
            ))
            return True

    def record_order_fills(self, execution_key: str, leg: BrokerAccount,
                           fills: tuple[tuple[str, float, float], ...], terminal: bool) -> int:
        """Only close a tracked order after its complete final fill history is durable."""
        with self.audit.serialized():
            self.audit.require_intact()
            count = 0
            for fill_id, shares, price in fills:
                count += self.record_fill(execution_key=execution_key, fill_id=fill_id,
                                          quantity=shares, price=price)
            if terminal and execution_key in self.audit.pending_orders():
                recorded = {e['extra']['fill_id'] for e in self.audit.records()
                            if e['kind'] == 'fill' and e['extra']['idempotency_key'] == execution_key}
                if recorded != {f[0] for f in fills}:
                    raise GateError('Final broker fill history conflicts with recorded fills')
                self.audit.append(AuditEntry(ts='', kind='fill_complete', dry_run=False,
                                             broker=leg.broker, account_id=leg.account_id,
                                             extra={'idempotency_key': execution_key}))
            return count

    def record_unrecorded_fill(self, *, execution_key: str, leg: BrokerAccount, problem: str) -> None:
        """An accepted order's fill evidence could not be recorded: halt until an operator reviews it."""
        self.audit.append(AuditEntry(
            ts='', kind='fill_unrecorded', dry_run=False, broker=leg.broker, account_id=leg.account_id,
            result='error', reason=problem,
            extra={'idempotency_key': execution_key, 'halt': 'unrecorded_fill'},
        ))

    def propose_order(
        self,
        intent: OrderIntent,
        provider: AccountStatusProvider,
        *,
        ref_price: float,
        stored_qty_by_account: dict[BrokerAccount, float] | None = None,
        force_reconcile: bool = False,
        reconcile_reason: str | None = None,
    ) -> tuple[Proposal, GateDecision]:
        """Run the full safety pipeline, then mint a proposal token.

        Returns (proposal, decision). decision.skipped_brokers names any
        accounts dropped from the fan-out for settled-cash/PDT reasons; the
        proposal binds to the FILTERED intent so execute() routes only to
        eligible accounts.
        """
        normalized = intent.normalized()
        try:
            check_freeze(normalized.ticker)
            for account in normalized.targets:
                self.breaker.check(account.broker)
            kept, skipped = filter_eligible_accounts(normalized, provider)
            unit_cost = leg_usd(normalized.qty, normalized.price, ref_price) or 0.0
            # Only local snapshot reads under this lock. Reserve before the next writer checks headroom.
            with self.audit.serialized():
                self._require_running()
                if normalized.side.value == 'buy':
                    funded = []
                    for target in kept:
                        reserved = self.audit.reserved_cash(self.proposal_store.buy_commitments(target),
                                                            getattr(provider, 'observed_since', None))
                        if reserved and unit_cost + reserved > provider.get_settled_cash(*target.as_tuple()):
                            skipped.append((*target.as_tuple(), 'insufficient_settled_cash:outstanding buys'))
                        else:
                            funded.append(target)
                    kept = tuple(funded)
                if not kept:
                    refusals = ', '.join(f'{broker}: {why.split(":")[0]}' for broker, _, why in skipped)
                    raise GateError(f'no eligible accounts after settled-cash/PDT filtering: {refusals}')
                filtered = replace(normalized, targets=kept)
                if force_reconcile and (not reconcile_reason or not reconcile_reason.strip()
                                        or len(normalized.targets) != 1 or normalized.dry_run
                                        or normalized.side.value != 'buy' or not stored_qty_by_account
                                        or kept[0] not in stored_qty_by_account or kept[0].account_id == 'primary'):
                    raise GateError('Reconciliation requires a measured, named single-account buy and review reason')
                differences = check_reconciliation(
                    filtered, provider, stored_qty_by_account or {},
                    epsilon=self.reconciliation_epsilon, force=force_reconcile,
                )
                estimated = estimate_usd(filtered, ref_price)
                check_per_order_limit(estimated)
                estimated_per_leg = {target: unit_cost for target in filtered.targets}
                check_daily_limit(estimated, self.audit, self.proposal_store.live_commitments())
                if force_reconcile:
                    if not differences:
                        raise GateError('No divergence to reconcile')
                    target, stored, observed = differences[0]
                    self.audit.append(AuditEntry(
                        ts='', kind='reconcile_override', dry_run=False, reason=reconcile_reason,
                        broker=target.broker, account_id=target.account_id, intent_hash=intent_hash(filtered),
                        extra={'ticker': filtered.ticker, 'stored': stored, 'observed': observed},
                    ))
                proposal = _propose_fanout(
                    intent=filtered,
                    estimated_usd_total=estimated,
                    estimated_usd_per_leg=estimated_per_leg,
                    store=self.proposal_store,
                    ttl_seconds=self.proposal_ttl_seconds,
                )
            self.audit.append(
                AuditEntry(
                    ts="",
                    kind="propose",
                    intent_hash=None,
                    token=proposal.proposal_id,
                    dry_run=filtered.dry_run,
                    result="ok",
                    extra={
                        "ticker": filtered.ticker,
                        "side": filtered.side.value,
                        "qty": filtered.qty,
                        "targets": [list(t.as_tuple()) for t in filtered.targets],
                        "estimated_usd": estimated,
                        "ttl_seconds": self.proposal_ttl_seconds,
                        "skipped_brokers": skipped,
                        "leg_count": proposal.leg_count,
                        "leg_tokens": [leg.token for leg in proposal.legs],
                    },
                )
            )
            return proposal, GateDecision(skipped_brokers=skipped)
        except GateError as e:
            self.audit.append(
                AuditEntry(
                    ts="",
                    kind="propose",
                    intent_hash=intent_hash(normalized),
                    dry_run=normalized.dry_run,
                    result="rejected",
                    reason=e.reason,
                    extra={
                        "ticker": normalized.ticker,
                        "side": normalized.side.value,
                        "message": str(e),
                    },
                )
            )
            raise

    def gate_execute_leg(
        self,
        leg_token: str,
        intent: OrderIntent,
        leg: BrokerAccount,
    ) -> tuple[GateDecision, LegProposal | None]:
        """Per-broker-leg validation. Called by each per-broker MCP before placing.

        - For live orders (dry_run=False): the broker MUST supply a valid
          leg_token. The intent supplied is the broker's single-target intent
          (`targets=(self_leg,)`). Its token is consumed atomically, and
          only if the leg's bound intent_hash matches.
        - For dry-run orders: leg_token is optional; if supplied it's
          validated, otherwise a synthetic idempotency_key is derived.
        """
        normalized = intent.normalized()
        if not normalized.dry_run and not leg_token:
            raise LiveOrderRequiresConfirmation(
                "live leg requires a leg confirmation_token from a prior "
                "propose_order call"
            )
        consumed: LegProposal | None = None
        if leg_token:
            with self.audit.serialized():
                self._require_running()
                # Old stored proposals also have to meet today's price policy.
                if not normalized.dry_run:
                    check_per_order_limit(estimate_usd(normalized, 0.0))
                consumed = self.proposal_store.consume_leg(leg_token, intent_hash(normalized))
        try:
            # Checked again here: the ticker may have been frozen since the proposal.
            check_freeze(normalized.ticker)
            self.breaker.check(leg.broker)
        except GateError as exc:
            if consumed is not None:
                self.audit.append(AuditEntry(ts='', kind='execute', token=leg_token,
                                             dry_run=normalized.dry_run, result='rejected', reason=exc.reason))
            raise
        key = idempotency_key(leg_token or "dryrun", leg.broker, leg.account_id)
        return GateDecision(idempotency_key=key), consumed

    def record_leg_outcome(
        self,
        *,
        token: str,
        intent: OrderIntent,
        leg: BrokerAccount,
        idempotency_key_value: str,
        result: str,
        reason: str | None = None,
        usd_amount: float | None = None,
        missing_fill_details: bool = False,
        broker_order_id: int | None = None,
    ) -> None:
        normalized = intent.normalized()
        # The breaker counts what brokers did; a dry-run leg contacted none,
        # so it neither clears nor extends a broker's error streak.
        if not normalized.dry_run:
            if result == "ok":
                self.breaker.record_success(leg.broker)
            else:
                self.breaker.record_failure(leg.broker, reason or "unknown")
        with self.audit.serialized():
            halt = 'missing_fill_details' if missing_fill_details else None
            if not normalized.dry_run and result == 'error':
                _, streaks = self.audit.risk_state()
                if streaks.get(leg.broker, 0) + 1 >= self.breaker.threshold:
                    halt = 'consecutive_errors'
            self.audit.append(AuditEntry(
                ts='', kind='execute', intent_hash=intent_hash(normalized), token=token or None,
                broker=leg.broker, account_id=leg.account_id, dry_run=normalized.dry_run,
                result=result, reason=reason,
                extra={'ticker': normalized.ticker, 'side': normalized.side.value, 'qty': normalized.qty,
                       'idempotency_key': idempotency_key_value, 'usd_amount': usd_amount, 'halt': halt,
                       'broker_order_id': broker_order_id},
            ))
