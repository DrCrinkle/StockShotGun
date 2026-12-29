"""ExecutionEngine — the order-execution core every surface sits on (ADR 0006).

Imports only `execution/`, `enforcement/`, `brokers/` and the stdlib — never
`agentic/`, and never the RSA domain (its tools sit on top of the engine).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from enforcement.account_checks import AccountSnapshot
from enforcement.limits import estimate_usd
from typing import Any

from brokers import registry
from brokers.accounts import BLIND_ACCOUNT_ID, is_blind
from brokers.registry import ValidateFn
from execution.in_process import (
    AccountDiscoveryError,
    BrokerUnavailable,
    InProcessBroker,
    ResolvedBroker,
    UnavailableBroker,
    load_broker,
)
from execution.ports import BrokerPort, ExecutionResult, PlaceResult
from execution.telemetry import logged_tool
from enforcement import (
    AccountStatusProvider,
    BrokerAccount,
    EnforcementCore,
    GateError,
    LegProposal,
    OrderIntent,
    OrderSide,
)


PREFLIGHT_REASON_LIMIT = 100


def preflight_reason(raw: Any) -> str:
    """A broker's pre-flight refusal as one line of at most
    `PREFLIGHT_REASON_LIMIT` characters: the first non-blank line of its
    message, or "validation failed" when it gave none."""
    lines = [line.strip() for line in str(raw or "").splitlines() if line.strip()]
    return lines[0][:PREFLIGHT_REASON_LIMIT] if lines else "validation failed"


class UnknownBroker(LookupError):
    """The engine holds no broker by that name, so nothing was tried. An
    engine built from the registry holds every enabled broker, one that
    failed to load included (`UnavailableBroker`), so this is a name the
    registry does not enable."""


class PermissiveAccountStatusProvider:
    """For explicit simulations only. Production buys use fresh per-account evidence."""

    def get_settled_cash(self, broker: str, account_id: str) -> float:
        return 10_000_000.0

    def get_day_trades_in_window(self, broker: str, account_id: str) -> int:
        return 0

    def get_observed_qty(self, broker: str, account_id: str, ticker: str) -> float:
        return 0.0


class AccountTargetError(ValueError):
    """A `--account` selector named a broker or account that discovery did not.

    Raised before the intent is built, so nothing is proposed and no token is
    minted against a target that does not exist.
    """


class NoBrokerDiscovered(GateError):
    """Every broker in the order sat out account discovery, so there is no
    target to propose to. `skips` is each broker's `(broker, detail)`, as
    `propose` reports discovery skips. A refusal like any gate refusal to a
    caller that does not tell it apart; the order-submission flow drops the
    order instead, so one broker's failed discovery cannot stop a run."""

    reason = "account_discovery_failed"

    def __init__(self, skips: list[tuple[str, str]]) -> None:
        self.skips = skips
        super().__init__(
            "every broker sat out account discovery: "
            + "; ".join(f"{broker}: {detail}" for broker, detail in skips)
        )


class UnknownAccountError(AccountTargetError):
    """The selection named accounts discovery did not list at a broker that
    is in the order and was discovered: the broker no longer lists them (or
    never did). `unknown` maps each such broker to those accounts. Every
    other `AccountTargetError` is a selection that could never be honored
    (a broker outside the order, a blind broker)."""

    def __init__(self, unknown: dict[str, list[str]], discovered: dict[str, list[str]]) -> None:
        self.unknown = unknown
        super().__init__(
            "; ".join(
                f"--account named {', '.join(accounts)} at {broker}, which has "
                f"{', '.join(discovered[broker]) or 'no discovered accounts'}."
                for broker, accounts in unknown.items()
            )
        )


def filter_accounts_by_selection(
    accounts_by_broker: dict[str, list[str]],
    selection: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    """Narrow discovered accounts to the operator's `--account` selection.

    An empty or absent selection returns discovery untouched — every account at
    every selected broker, which is the documented default (ADR 0007). Order
    follows discovery, not the order the operator typed, so the intent hash does
    not depend on argument order.
    """
    if not selection:
        return accounts_by_broker

    unknown_brokers = [b for b in selection if b not in accounts_by_broker]
    if unknown_brokers:
        raise AccountTargetError(
            f"--account named broker(s) {', '.join(unknown_brokers)}, which are "
            f"not in this order's broker set ({', '.join(accounts_by_broker) or 'none'})."
        )

    filtered: dict[str, list[str]] = {}
    unknown: dict[str, list[str]] = {}
    for broker, discovered in accounts_by_broker.items():
        wanted = selection.get(broker)
        if wanted is None:
            filtered[broker] = discovered
            continue
        missing = [a for a in wanted if a not in discovered]
        if missing:
            unknown[broker] = missing
        filtered[broker] = [a for a in discovered if a in wanted]
    if unknown:
        raise UnknownAccountError(unknown, accounts_by_broker)
    return filtered


def reject_untargetable_brokers(
    selection: dict[str, list[str]] | None,
    account_scoped_brokers: set[str],
    known_brokers: set[str],
) -> None:
    """Refuse `--account` for brokers whose trade fn cannot target one account.

    A blind broker places across every account at once, so there is no honest
    way to honor a per-account selection for it. Saying so by name is more use
    than letting the selector fail later against the blind placeholder.

    `known_brokers` is this order's broker set. A name outside it is not a
    blind broker — it is a broker that does not exist here (a typo, or one
    excluded from `--broker`), and calling it "migration pending" would be a
    false explanation. Those pass through to `filter_accounts_by_selection`,
    which reports them as unknown.
    """
    if not selection:
        return
    blind = sorted(
        b
        for b in selection
        if b in known_brokers and b not in account_scoped_brokers
    )
    if blind:
        raise AccountTargetError(
            f"--account is not supported for {', '.join(blind)} yet: their trade "
            "functions place across every account at once. Omit --account for "
            "these brokers to use all of their accounts (ADR 0007, migration "
            "pending)."
        )




def resolve_enabled_brokers() -> dict[str, ResolvedBroker | BrokerUnavailable]:
    """Every enabled broker in the registry, resolved, or the reason it could
    not be (`load_broker`).

    Resolving imports that broker's module. It happens here, not at
    module-load, so one broker SDK's import failure leaves the others
    working; the failed broker is kept with its reason, never dropped.
    """
    return {spec.name: load_broker(spec) for spec in registry.enabled_specs()}


@dataclass
class ExecutionEngine:
    """In-process engine holding one port per enabled broker: an
    `InProcessBroker`, or an `UnavailableBroker` for one that failed to load."""

    broker_servers: dict[str, BrokerPort]
    core: EnforcementCore
    provider: AccountStatusProvider | None
    # Each broker's pre-flight check (`validate_targets`); a broker without
    # one passes pre-flight.
    validators: dict[str, ValidateFn] = field(default_factory=dict)
    ledger_lookup: Callable[[str, tuple[BrokerAccount, ...]], dict[BrokerAccount, float]] | None = None
    reconcile_reason: str | None = None

    @classmethod
    def from_all_brokers(cls, core: EnforcementCore | None = None) -> "ExecutionEngine":
        return cls.from_brokers(resolve_enabled_brokers(), core=core)

    @classmethod
    def from_brokers(
        cls,
        brokers: dict[str, ResolvedBroker | BrokerUnavailable],
        core: EnforcementCore | None = None,
        provider: AccountStatusProvider | None = None,
    ) -> "ExecutionEngine":
        """An engine over `brokers`, as `resolve_enabled_brokers` returns
        them. A broker that failed to load is held as an `UnavailableBroker`
        (no validate fn: pre-flight passes it, and account discovery skips it
        with its reason)."""
        c = core or EnforcementCore.from_default_paths()
        servers: dict[str, BrokerPort] = {}
        validators: dict[str, ValidateFn] = {}
        for name, broker in brokers.items():
            if isinstance(broker, BrokerUnavailable):
                spec = registry.get(name)
                if spec is None:
                    raise ValueError(f"{name!r} is not a registered broker")
                servers[name] = UnavailableBroker(spec, broker)
                continue
            servers[name] = InProcessBroker(broker, core=c)
            if broker.validate_fn is not None:
                validators[name] = broker.validate_fn
        return cls(
            broker_servers=servers,
            core=c,
            provider=provider,
            validators=validators,
        )

    def _resolve_brokers(self, brokers: list[str] | str | None) -> list[str]:
        if brokers is None:
            return list(self.broker_servers.keys())
        if isinstance(brokers, str):
            brokers = [brokers]
        unknown = [b for b in brokers if b not in self.broker_servers]
        if unknown:
            raise GateError(f"unknown broker(s): {unknown}")
        return brokers

    def account_scoped(self, broker: str) -> bool:
        """Whether this engine sends `broker` one leg per account: its port's
        flag, the one discovery and dispatch read. A caller that reasons about
        legs (which account placed) asks here, never the registry, so it reads
        the legs the way they were made. A broker this engine does not run is
        not scoped; an order to it is refused at propose."""
        server = self.broker_servers.get(broker)
        return server is not None and server.account_scoped

    async def read_holdings(self, broker: str, symbol: str | None) -> Any:
        """One broker's holdings (of `symbol`, or all), raising when the read
        fails and `UnknownBroker` when this engine runs no such broker. Every
        surface's holdings read comes through here or `get_holdings`."""
        server = self.broker_servers.get(broker)
        if server is None:
            raise UnknownBroker(broker)
        return await server.get_holdings_at_broker(symbol)

    @logged_tool(tool="router.list_brokers")
    async def list_brokers(self) -> dict[str, Any]:
        """Aggregate per-broker health into a single response."""
        results = await asyncio.gather(
            *(srv.health_check() for srv in self.broker_servers.values()),
            return_exceptions=True,
        )
        items: list[dict[str, Any]] = []
        for name, res in zip(self.broker_servers.keys(), results):
            if isinstance(res, BaseException):
                items.append({**registry.capabilities(name), 'broker': name, 'ok': False,
                              'health': 'unavailable', 'breaker_open': None, 'error': str(res)})
            else:
                items.append(res)
        return {"brokers": items, "count": len(items)}

    @logged_tool(tool="router.get_holdings")
    async def get_holdings(
        self,
        ticker: str | None = None,
        brokers: list[str] | str | None = None,
    ) -> dict[str, Any]:
        """Fan out `get_holdings_at_broker` across selected brokers in parallel."""
        names = self._resolve_brokers(brokers)
        results = await asyncio.gather(
            *(self.read_holdings(n, ticker) for n in names),
            return_exceptions=True,
        )
        per_broker: list[dict[str, Any]] = []
        for name, res in zip(names, results):
            if isinstance(res, Exception):
                per_broker.append({"broker": name, "ok": False, "error": str(res)})
            else:
                per_broker.append({"broker": name, "ok": True, "holdings": res})
        return {"ticker": ticker, "brokers": per_broker}

    @logged_tool(tool="router.validate_targets")
    async def validate_targets(
        self,
        *,
        selected_brokers: list[str],
        action: str,
        quantity: float,
        ticker: str,
        price: float | None,
        timeout: float = 15.0,
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """Run broker-SDK-level pre-flight validation concurrently, BEFORE
        proposing/gating. This is not enforcement — it's a fail-fast check
        against each broker's own validation function so bad legs are caught
        before a proposal is even minted, instead of surfacing mid-fan-out.

        Outcome per broker:

          - broker with no validate fn  -> validated (pass through)
          - validate fn -> (True, _)    -> validated
          - validate fn -> (None, _)    -> validated (no creds; the trade fn handles it)
          - validate fn -> (False, r)   -> skipped (broker, r)
          - validate fn raises          -> skipped (broker, its message)
          - validate fn times out       -> skipped (broker, "Validation timed out")

        Every reason is normalized here, and only here: brokers return or
        raise their raw message, which becomes one line of at most
        `PREFLIGHT_REASON_LIMIT` characters.

        The validate fns are this engine's own (`validators`, resolved from the
        same specs as its broker servers). Returns (validated, skipped); both
        preserve `selected_brokers` order. `skipped` is a list of
        (broker, reason) tuples.
        """
        validated_set: set[str] = set()
        skipped_map: dict[str, str] = {}

        to_validate: dict[str, ValidateFn] = {}
        for broker in selected_brokers:
            fn = self.validators.get(broker)
            if fn is None:
                validated_set.add(broker)
            else:
                to_validate[broker] = fn

        async def _run_one(fn: Any) -> tuple[Any, str]:
            try:
                return await asyncio.wait_for(
                    fn(action, quantity, ticker, price), timeout=timeout
                )
            except asyncio.TimeoutError:
                return (False, "Validation timed out")
            except Exception as exc:  # noqa: BLE001 — any broker error means "can't validate"
                return (False, str(exc))

        if to_validate:
            brokers = list(to_validate)
            results = await asyncio.gather(*(_run_one(to_validate[b]) for b in brokers))
            for broker, result in zip(brokers, results):
                verdict = result[0]
                if verdict is True or verdict is None:
                    validated_set.add(broker)
                else:
                    skipped_map[broker] = preflight_reason(result[1])

        validated = [b for b in selected_brokers if b in validated_set]
        skipped = [(b, skipped_map[b]) for b in selected_brokers if b in skipped_map]
        return validated, skipped

    async def _discover_accounts(
        self, brokers: list[str]
    ) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
        """Per-broker account_ids — one `list_accounts_at_broker` call per
        broker, in parallel.

        Returns `(accounts_by_broker, discovery_skips)`. A broker whose
        discovery raises is EXCLUDED from the fan-out and reported in
        `discovery_skips` as `(broker, detail)`; its siblings are unaffected.

        The usual cause is `AccountDiscoveryError`: an `account_scoped`
        broker whose session yielded no real ids, which a merely expired
        token is enough to cause. Raising here would turn one broker's dead
        token into an estate-wide abort mid-buy-window, so the skip is per
        broker. It is surfaced rather than swallowed: `propose_order` merges
        `discovery_skips` into its `skipped_brokers` (ADR 0007). A broker
        that failed to load (`BrokerUnavailable`) sits the order out here
        the same way, with its load failure as the detail.
        """
        async def _one(name: str) -> tuple[str, list[str]]:
            return name, await self.broker_servers[name].list_accounts_at_broker()

        results = await asyncio.gather(
            *(_one(n) for n in brokers), return_exceptions=True
        )
        out: dict[str, list[str]] = {}
        skips: list[tuple[str, str]] = []
        # `gather` preserves argument order, so the i-th result is `brokers[i]`
        # — the only way to name the broker behind a raised exception, which
        # carries no attribute for it.
        for broker_name, r in zip(brokers, results):
            if isinstance(r, (AccountDiscoveryError, BrokerUnavailable)):
                skips.append((broker_name, str(r)))
                continue
            if isinstance(r, Exception):
                skips.append((broker_name, f"{type(r).__name__}: {r}"))
                continue
            if isinstance(r, BaseException):
                raise r
            name, accounts = r
            # Order-preserving dedup: a broker session that reports the same
            # account_id twice must not produce two legs, which would be two
            # orders on the same account.
            deduped = list(dict.fromkeys(str(a) for a in accounts or []))
            if self.broker_servers[name].account_scoped:
                # Every leg at a scoped broker names its account, whatever
                # port discovered it: a blind leg there would place with no
                # account to record the placement under.
                named = [a for a in deduped if not is_blind(a)]
                if not named:
                    skips.append(
                        (
                            name,
                            f"{name} is account-scoped but account discovery "
                            f"returned {list(accounts or [])!r}: no account to place in",
                        )
                    )
                    continue
                out[name] = named
                continue
            out[name] = deduped if deduped else [BLIND_ACCOUNT_ID]
        return out, skips

    def _build_intent(
        self,
        *,
        ticker: str,
        side: str,
        qty: float,
        accounts_by_broker: dict[str, list[str]],
        price: float | None,
        dry_run: bool,
    ) -> OrderIntent:
        targets = tuple(
            BrokerAccount(name, account_id)
            for name, accounts in accounts_by_broker.items()
            for account_id in accounts
        )
        return OrderIntent(
            ticker=ticker,
            side=OrderSide(side),
            qty=qty,
            targets=targets,
            price=price,
            dry_run=dry_run,
        )

    async def sync_fills(self) -> dict[str, int]:
        """Reconcile durable placements without holding the audit lock over broker I/O."""
        audit = self.core.audit
        with audit.serialized():
            audit.require_intact()
            pending = audit.pending_orders()
        recorded = failed = 0
        for key, event in pending.items():
            leg = BrokerAccount(event['broker'], event['account_id'])
            extra = event['extra']
            try:
                read = registry.resolve_fill_lookup(leg.broker)
                if read is None:
                    raise ValueError('Unavailable broker')
                evidence = await asyncio.wait_for(read(
                    leg.account_id, extra['broker_order_id'], extra['ticker'], extra['side'], extra['qty']
                ), timeout=15)
                if evidence is None or evidence.order_id != extra['broker_order_id']:
                    raise ValueError('Missing order evidence')
            except Exception:
                # Preserve the pending entry for the next sync; never expose SDK payloads.
                failed += 1
                continue
            try:
                recorded += self.core.record_order_fills(key, leg, evidence.fills, evidence.terminal)
                if evidence.incomplete:
                    raise GateError('Incomplete broker fill history')
            except GateError as exc:
                self.core.record_unrecorded_fill(execution_key=key, leg=leg, problem=str(exc))
                failed += 1
        if failed:
            raise GateError(f'Cannot reconcile fills for {failed} order(s); retry sync-fills before trading')
        with audit.serialized():
            return {'checked': len(pending), 'recorded': recorded, 'pending': len(audit.pending_orders())}

    @logged_tool(tool="router.propose_order")
    async def propose_order(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None = None,
        price: float | None = None,
        dry_run: bool = True,
        accounts: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """Mint a proposal for this order.

        Discovers accounts per broker (multi-account fan-out), narrows them by
        `accounts`, then runs the full enforcement pipeline (freeze list,
        circuit breaker, settled-cash filter, reconciliation, per-order and
        daily limits, audit-log emission) and returns the proposal id with its
        estimate. Each leg carries its own confirmation token bound to its
        EXACT (broker, account) target; `execute_order` looks the legs up by
        `proposal_id`.
        """
        return await self.propose(
            ticker=ticker,
            qty=qty,
            side=side,
            brokers=brokers,
            price=price,
            dry_run=dry_run,
            accounts=accounts,
        )

    async def propose(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None,
        price: float | None,
        dry_run: bool,
        accounts: dict[str, list[str]] | None,
    ) -> dict[str, Any]:
        """`propose_order` without its tool-call log line, for a caller that is
        itself a logged tool (the router's `sell_arrived`)."""
        names = self._resolve_brokers(brokers)
        accounts_by_broker, discovery_skips = await self._discover_accounts(names)
        if names and not accounts_by_broker:
            raise NoBrokerDiscovered(discovery_skips)
        reject_untargetable_brokers(
            accounts,
            {n for n in names if self.broker_servers[n].account_scoped},
            known_brokers=set(names),
        )
        # A broker that sat out discovery is a skip like any other: its
        # selection goes with it rather than refusing the whole order.
        sat_out = {broker for broker, _ in discovery_skips}
        if accounts:
            accounts = {b: ids for b, ids in accounts.items() if b not in sat_out} or None
        accounts_by_broker = filter_accounts_by_selection(accounts_by_broker, accounts)
        intent = self._build_intent(
            ticker=ticker,
            side=side,
            qty=qty,
            accounts_by_broker=accounts_by_broker,
            price=price,
            dry_run=dry_run,
        )
        provider = self.provider
        stored: dict[BrokerAccount, float] = {}
        if provider is None and not dry_run:
            # A blind adapter may multiply the quantity after admission. A single
            # leg is not a financial bound until it names exactly one destination.
            for name in list(accounts_by_broker):
                if not self.account_scoped(name):
                    discovery_skips.append((name, 'Live account fan-out unavailable; cannot bound commitment'))
                    del accounts_by_broker[name]
                elif registry.resolve_fill_lookup(name) is None:
                    discovery_skips.append((name, 'Live fill lookup unavailable for this broker'))
                    del accounts_by_broker[name]
            if not accounts_by_broker:
                raise NoBrokerDiscovered(discovery_skips)
            await self.sync_fills()
            intent = self._build_intent(ticker=ticker, side=side, qty=qty, accounts_by_broker=accounts_by_broker,
                                        price=price, dry_run=False).normalized()
            estimate_usd(intent, 0.0)
            snapshot = AccountSnapshot(intent.ticker)
            if intent.side == OrderSide.BUY:
                async def observe(target: BrokerAccount) -> None:
                    reader = registry.resolve_account_snapshot(target.broker)
                    if reader is None:
                        return
                    try:
                        facts = await asyncio.wait_for(reader(target.account_id, intent.ticker), timeout=15)
                    except Exception:
                        # Missing facts become per-account skips, never permission.
                        return
                    if facts is not None:
                        snapshot.facts[target] = facts

                await asyncio.gather(*(observe(t) for t in intent.targets))
                if snapshot.facts:
                    if self.ledger_lookup is None:
                        raise GateError('Ledger unavailable for buy reconciliation')
                    stored = self.ledger_lookup(intent.ticker, tuple(snapshot.facts))
            provider = snapshot
        if self.reconcile_reason and (dry_run or len(intent.targets) != 1 or intent.side != OrderSide.BUY):
            raise GateError('Reconciliation exception requires one live buy account')
        proposal, decision = self.core.propose_order(
            intent,
            provider if provider is not None else PermissiveAccountStatusProvider(),
            ref_price=price if price is not None else 0.0,
            stored_qty_by_account=stored,
            force_reconcile=bool(self.reconcile_reason),
            reconcile_reason=self.reconcile_reason,
        )
        # Only show the actual reserved targets, not accounts dropped by the gate.
        reserved = {(leg.broker, leg.account_id) for leg in proposal.legs}
        accounts_by_broker = {
            name: selected for name, ids in accounts_by_broker.items()
            if (selected := [a for a in ids if (name, a) in reserved])
        }
        return {
            "proposal_id": proposal.proposal_id,
            "valid_until_ts": proposal.valid_until_ts,
            "ttl_seconds": self.core.proposal_ttl_seconds,
            "estimated_usd": proposal.estimated_usd,
            "brokers": names,
            "accounts_by_broker": accounts_by_broker,
            "leg_count": proposal.leg_count,
            "ticker": intent.ticker,
            "side": intent.side.value,
            "qty": intent.qty,
            "price": intent.price,
            "dry_run": intent.dry_run,
            # Two sources, one list the operator reads: the gate's own skips
            # (insufficient settled cash, breaker open, ...) and the brokers
            # account discovery excluded. Merged here rather
            # than pushed into `decision.skipped_brokers` — that dataclass
            # belongs to `enforcement`, and discovery is an engine concern.
            "skipped_brokers": [
                {"broker": b, "account_id": a, "reason": r}
                for (b, a, r) in decision.skipped_brokers
            ]
            + [
                {
                    "broker": b,
                    "account_id": "",
                    "reason": NoBrokerDiscovered.reason,
                    "detail": d,
                }
                for (b, d) in discovery_skips
            ],
        }

    def withdraw_proposal(self, proposal_id: str) -> None:
        """Give up a proposal that will not be executed, so it stops holding budget."""
        self.core.proposal_store.withdraw(proposal_id)

    @logged_tool(tool="router.execute_order")
    async def execute_order(
        self,
        *,
        proposal_id: str,
        dry_run: bool = True,
    ) -> ExecutionResult:
        """Fan out the live order using a previously minted fan-out proposal.

        Per-leg-token model:
          1. Look up the Proposal by `proposal_id` — pulls all N LegProposals.
          2. Dispatch each leg via `place_at_broker` with that leg's own
             token. The broker validates the leg token against its
             single-target intent (consumed atomically inside the gate).
          3. Per-leg failures isolate; one leg's intent_mismatch or
             token_already_used does NOT halt sibling legs.

        The agent supplies ONLY `proposal_id` and `dry_run` — ticker, qty,
        side, brokers, accounts, and the matching intent_hash are looked up
        from the master Proposal record. This makes execute idempotent on
        the agent side: the same proposal_id reliably names the same intent.
        """
        proposal = self.core.proposal_store.get_proposal(proposal_id)
        if proposal is None:
            return ExecutionResult.rejected(
                proposal_id, dry_run, "proposal_not_found", f"no proposal with id {proposal_id}"
            )
        if not proposal.legs:
            return ExecutionResult.rejected(
                proposal_id, dry_run, "empty_proposal", "proposal has no legs"
            )
        # dry_run is bound into each leg's intent_hash, so a proposal is born
        # live-or-dry. Enforce that the caller's dry_run matches what was minted
        # rather than silently flipping the order's mode (or failing every leg
        # with an opaque intent_mismatch).
        if dry_run != proposal.dry_run:
            return ExecutionResult.rejected(
                proposal_id,
                dry_run,
                "dry_run_mismatch",
                f"proposal minted with dry_run={proposal.dry_run}; "
                f"execute called with dry_run={dry_run}",
            )

        # The Proposal is self-describing (ADR 0005): it carries the order
        # params it authorizes, so execute is sufficient from the durable store
        # alone — no engine-side intent cache, works across restarts and across
        # processes. The per-leg intent_hash remains the security authority.
        side = proposal.side.value

        def failed(leg: LegProposal, reason: str, detail: str) -> PlaceResult:
            return PlaceResult(
                broker=leg.broker,
                account_id=leg.account_id,
                ok=False,
                dry_run=dry_run,
                idempotency_key="",
                reason=reason,
                detail=detail,
            )

        async def place(leg: LegProposal) -> PlaceResult:
            # A proposal can outlive the broker set that minted it (executed
            # in another process, or after a restart in which the broker
            # failed to load): a per-leg failure, not an error that aborts
            # the whole fan-out.
            server = self.broker_servers.get(leg.broker)
            if server is None:
                return failed(
                    leg, BrokerUnavailable.reason, f"no broker server registered for {leg.broker!r}"
                )
            try:
                return await server.place_at_broker(
                    ticker=proposal.ticker,
                    qty=proposal.qty,
                    side=side,
                    price=proposal.price,
                    account_id=leg.account_id,
                    dry_run=dry_run,
                    confirmation_token=leg.token,
                )
            except BrokerUnavailable as unavailable:
                return failed(leg, BrokerUnavailable.reason, str(unavailable))
            except Exception as exc:  # noqa: BLE001 — one leg's failure must not sink its siblings
                return failed(leg, "exception", str(exc))

        legs = await asyncio.gather(*(place(leg) for leg in proposal.legs))
        return ExecutionResult(
            proposal_id=proposal_id,
            dry_run=dry_run,
            ticker=proposal.ticker,
            side=side,
            qty=proposal.qty,
            legs=tuple(legs),
        )

    @logged_tool(tool="router.place_order")
    async def place_order(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        brokers: list[str] | str | None = None,
        price: float | None = None,
        dry_run: bool = True,
        proposal_id: str | None = None,
    ) -> ExecutionResult:
        """Convenience: propose-then-execute in one call.

        - With no proposal_id + dry_run=True: propose + execute as dry-run preview.
        - With no proposal_id + dry_run=False: REJECTED (live order requires
          the explicit two-step propose / execute flow).
        - With proposal_id: skip propose, execute against the stored proposal.
        """
        if proposal_id is None and not dry_run:
            raise GateError(
                "live place_order requires a proposal_id from a prior "
                "propose_order call; auto-confirmed single-call live orders are "
                "explicitly forbidden (ISC-18)"
            )
        if proposal_id is None:
            proposal = await self.propose_order(
                ticker=ticker,
                qty=qty,
                side=side,
                brokers=brokers,
                price=price,
                dry_run=True,
            )
            proposal_id = proposal["proposal_id"]
        return await self.execute_order(
            proposal_id=proposal_id,
            dry_run=dry_run,
        )
