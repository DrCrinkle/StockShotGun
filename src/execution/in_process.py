"""In-process broker runtime.

Each broker is described by a `BrokerMCPSpec` (built from the registry's pure-data
`BrokerSpec`). `InProcessBroker` wraps the broker's `brokers.<broker>.{Trade,
GetHoldings}` functions with: (a) per-broker rate limiting, (b) enforcement-leg
validation (intent-binding + token check), (c) per-broker circuit-breaker
success/failure recording, (d) audit-log emission via EnforcementCore.

Defense in depth: the engine has already called `EnforcementCore.propose_order`
and minted a token. `InProcessBroker` receives that token and re-validates it via
`EnforcementCore.gate_execute_leg` — it does not trust the engine.

This module imports nothing from `agentic/`: the broker runtime is a neutral
execution concern, satisfying `execution.ports.BrokerPort`. The MCP *transport*
(FastMCP tool wrapping, stdio) lives in `agentic/_base.py`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from brokers import registry
from brokers.accounts import BLIND_ACCOUNT_ID, is_blind
from enforcement import (
    BrokerAccount,
    EnforcementCore,
    GateError,
    OrderIntent,
    OrderSide,
)
from enforcement.limits import leg_usd
from execution.ports import PlaceResult
from execution.redaction import strip_credentials
from execution.telemetry import logged_tool

# Blind shape: (side, qty, ticker, price), the contract every trade fn satisfies.
# Account-scoped trade fns (spec.account_scoped_trade=True) ADDITIONALLY accept
# an `account_id: str` keyword; `place_at_broker` passes it only when the flag
# is set, so this alias undersells their real signature.
TradeFn = Callable[[str, float, str, float | None], Awaitable[Any]]
HoldingsFn = Callable[[str | None], Awaitable[Any]]
ValidateFn = Callable[[str, float, str, float | None], Awaitable[Any]]
ListAccountsFn = Callable[[], Awaitable[list[str]]]


class AccountDiscoveryError(RuntimeError):
    """A multi-account broker produced no real account ids.

    `session_manager_accounts` falls back to the blind placeholder whenever a
    session has no `account_ids` field. For an account-blind broker that
    placeholder is correct. For one whose spec claims `multi_account=True` it
    means the session initializer never published real ids, and continuing
    would dispatch a placeholder leg that `place_at_broker` then rejects as
    `account_scoped_dispatch_unsupported`, a message that blames the trade fn
    rather than the session. Fail here instead, where the cause is visible.
    """


async def _default_single_account() -> list[str]:
    """Default `list_accounts_fn`: one blind leg. Multi-account brokers
    discover their real ids from the session instead."""
    return [BLIND_ACCOUNT_ID]


async def session_manager_accounts(broker_name: str) -> list[str]:
    """The `account_ids` the broker's session published, else the blind
    placeholder: the broker is unknown, its session is not up yet or is not
    a dict (Schwab's is a client object), or it published no ids.

    The placeholder keeps `propose_order` working with one blind leg before
    real discovery has run; `list_accounts_at_broker` refuses it for a
    `multi_account` broker (`AccountDiscoveryError`).
    """
    from brokers.session_manager import session_manager

    spec = registry.get(broker_name)
    session = session_manager.sessions.get(spec.session_key) if spec else None
    if not isinstance(session, dict) or not session.get("account_ids"):
        return [BLIND_ACCOUNT_ID]
    return [str(a) for a in session["account_ids"]]


def make_session_accounts_fn(broker_name: str) -> ListAccountsFn:
    """Build a `list_accounts_fn` closure bound to a broker name. Use in a
    broker SPEC: `list_accounts_fn=make_session_accounts_fn("Fennel")`.

    The closure reads from `brokers.session_manager.sessions[session_key]`
    at every call, so account changes between sessions (e.g., a new IRA
    added at the broker) surface on the next call without restart.
    """

    async def _fn() -> list[str]:
        return await session_manager_accounts(broker_name)

    return _fn


@dataclass(frozen=True)
class BrokerMCPSpec:
    """Per-broker runtime configuration.

    Built from the registry's pure-data `BrokerSpec` via `build_broker_mcp_spec`
    — resolving the function refs imports only that broker's module.
    """

    name: str
    trade_fn: TradeFn
    holdings_fn: HoldingsFn
    validate_fn: ValidateFn | None = None
    list_accounts_fn: ListAccountsFn = _default_single_account
    requires_mfa: bool = False
    supports_fractional: bool = False
    # Mirrors the registry's BrokerSpec flags (see brokers/registry.py for the
    # contract). When account_scoped_trade is False, place_at_broker refuses a
    # leg carrying a real account id rather than dispatch it account-blind.
    account_scoped_trade: bool = False
    multi_account: bool = False
    rate_limit: float = 10.0
    notes: str = ""


def build_broker_mcp_spec(spec: "registry.BrokerSpec") -> BrokerMCPSpec:
    """Build the runtime ``BrokerMCPSpec`` from a pure-data registry ``BrokerSpec``.

    Resolving the function refs imports the broker module — so building one
    spec imports only that broker, not all thirteen. The registry's
    ``multi_account`` flag maps to the session-manager-backed account discovery
    closure; everyone else fans out a single blind leg.

    ``account_scoped_trade``, ``multi_account`` and ``rate_limit`` thread straight
    through from the registry spec.
    """
    return BrokerMCPSpec(
        name=spec.name,
        trade_fn=registry.resolve_trade(spec.name),
        holdings_fn=registry.resolve_holdings(spec.name),
        validate_fn=registry.resolve_validate(spec.name),
        list_accounts_fn=(
            make_session_accounts_fn(spec.name)
            if spec.multi_account
            else _default_single_account
        ),
        account_scoped_trade=spec.account_scoped_trade,
        multi_account=spec.multi_account,
        rate_limit=spec.rate_limit,
        requires_mfa=spec.requires_mfa,
        supports_fractional=spec.supports_fractional,
        notes=spec.notes,
    )


class InProcessBroker:
    """In-process per-broker runtime.

    A thin layer wrapping the existing `brokers.<broker>.{Trade,GetHoldings}`
    functions with: (a) per-broker rate limiting, (b) enforcement-leg
    validation (intent-binding + token check), (c) per-broker circuit-breaker
    success/failure recording, (d) audit-log emission via EnforcementCore.

    Satisfies `execution.ports.BrokerPort`. The FastMCP/stdio transport that
    exposes these methods as MCP tools lives in `agentic/_base.py`.
    """

    def __init__(self, spec: BrokerMCPSpec, core: EnforcementCore | None = None):
        self.spec = spec
        self.core = core or EnforcementCore.from_default_paths()

    @property
    def account_scoped_trade(self) -> bool:
        return self.spec.account_scoped_trade

    @logged_tool(tool="health_check")
    async def health_check(self) -> dict[str, Any]:
        """Return broker health: rate-limit budget, breaker state, MFA flag.

        Read-only. The engine calls this when populating `list_brokers()`.
        """
        state = self.core.breaker._states.get(self.spec.name)  # noqa: SLF001 — same module pkg
        breaker_open = state.opened_at is not None if state else False
        return {
            "broker": self.spec.name,
            "ok": not breaker_open,
            "breaker_open": breaker_open,
            "requires_mfa": self.spec.requires_mfa,
            "supports_fractional": self.spec.supports_fractional,
            "notes": self.spec.notes,
        }

    @logged_tool(tool="get_holdings_at_broker")
    async def get_holdings_at_broker(self, ticker: str | None = None) -> Any:
        # ISC-16: every holdings read, whichever surface asked, leaves with
        # credential-shaped keys scrubbed from the broker SDK payload.
        return strip_credentials(await self.spec.holdings_fn(ticker))

    @logged_tool(tool="list_accounts_at_broker")
    async def list_accounts_at_broker(self) -> list[str]:
        """Return the account_ids this broker exposes for fan-out.

        Single-account brokers return the blind placeholder (the default). Multi-account
        brokers override by supplying a `list_accounts_fn` in their SPEC, and
        must yield real ids — see AccountDiscoveryError.
        """
        accounts = await self.spec.list_accounts_fn()
        if self.spec.multi_account and all(is_blind(a) for a in accounts):
            raise AccountDiscoveryError(
                f"{self.spec.name}: spec sets multi_account=True but account "
                f"discovery returned {accounts!r}. Its session initializer must "
                "populate real session['account_ids'] before the flags flip."
            )
        return accounts

    @logged_tool(tool="place_at_broker")
    async def place_at_broker(
        self,
        *,
        ticker: str,
        qty: float,
        side: str,
        price: float | None,
        account_id: str,
        dry_run: bool,
        confirmation_token: str,
    ) -> PlaceResult:
        """Place ONE leg of an order at this broker.

        Per-leg-token model: `confirmation_token` is a LEG token (one per
        broker+account in the fan-out), bound to a single-target intent
        matching this broker. Validation:
          1. Reconstruct the single-target intent (ticker, side, qty,
             targets=(self_leg,), price, dry_run)
          2. Call `core.gate_execute_leg(leg_token, intent, leg)` which
             atomically consumes the leg token and confirms the leg's bound
             intent_hash matches what was minted at propose_order
          3. On success, record leg outcome with the returned idempotency_key
        Subprocess isolation works through this same path — the trust model
        is the SAME for in-process and subprocess callers.
        """
        # Account-scoped dispatch guard. A leg addressed to a REAL account (not
        # the blind placeholder every single-account discovery path assigns)
        # cannot be honored by an account-blind trade_fn: the fn can't target
        # that account, and internally-fanning fns would place once per session
        # account PER LEG — N accounts x N legs = N^2 live orders. Fail the leg
        # loudly instead. Applies to dry-run legs too so rehearsals predict
        # live behavior.
        if not is_blind(account_id) and not self.spec.account_scoped_trade:
            return PlaceResult(
                ok=False,
                broker=self.spec.name,
                account_id=account_id,
                idempotency_key="",
                dry_run=dry_run,
                reason="account_scoped_dispatch_unsupported",
                detail=(
                    f"{self.spec.name}'s trade fn is account-blind (no account "
                    f"parameter); refusing to place leg for account "
                    f"{account_id!r} — it would dispatch to the broker's "
                    f"default/all accounts, not this one"
                ),
            )
        intent = OrderIntent(
            ticker=ticker,
            side=OrderSide(side),
            qty=qty,
            targets=(BrokerAccount(self.spec.name, account_id),),
            price=price,
            dry_run=dry_run,
        )
        leg = BrokerAccount(self.spec.name, account_id)
        try:
            decision, _consumed = self.core.gate_execute_leg(
                leg_token=confirmation_token,
                intent=intent,
                leg=leg,
            )
        except GateError as e:
            return PlaceResult(
                ok=False,
                broker=self.spec.name,
                account_id=account_id,
                idempotency_key="",
                dry_run=dry_run,
                reason=e.reason,
                detail=str(e),
            )

        idem = decision.idempotency_key or ""
        if dry_run:
            self.core.record_leg_outcome(
                token=confirmation_token,
                intent=intent,
                leg=leg,
                idempotency_key_value=idem,
                result="ok",
                usd_amount=leg_usd(qty, price),
            )
            return PlaceResult(
                ok=True,
                broker=self.spec.name,
                account_id=account_id,
                idempotency_key=idem,
                dry_run=True,
                detail="dry-run accepted",
            )

        try:
            # Pass this leg's account_id ONLY when the spec declares its trade
            # fn accepts it; account-blind trade fns are never called with it.
            if self.spec.account_scoped_trade:
                # `TradeFn` is typed as the blind 4-arg shape; account-scoped
                # fns accept `account_id` by convention, and this is the one
                # call site that relies on it, gated on the spec flag.
                trade_result = await self.spec.trade_fn(  # type: ignore[call-arg]
                    side, qty, ticker, price, account_id=account_id
                )
            else:
                trade_result = await self.spec.trade_fn(side, qty, ticker, price)
        except Exception as e:  # SDK exceptions vary widely — surface as a leg-failure
            self.core.record_leg_outcome(
                token=confirmation_token,
                intent=intent,
                leg=leg,
                idempotency_key_value=idem,
                result="error",
                reason="broker_sdk_failure",
                usd_amount=leg_usd(qty, price),
            )
            return PlaceResult(
                ok=False,
                broker=self.spec.name,
                account_id=account_id,
                idempotency_key=idem,
                dry_run=False,
                reason="broker_sdk_failure",
                detail=str(e),
            )

        # Only `True` means the broker placed the order. `False` is a definite
        # refusal; `None` is a broker that was skipped (no session) or bailed
        # before sending (no token, no accounts). Neither placed anything, so
        # neither may be recorded as placed. An outcome the broker cannot know
        # (a timeout after submit) must RAISE, which records broker_sdk_failure.
        if trade_result is not True:
            self.core.record_leg_outcome(
                token=confirmation_token,
                intent=intent,
                leg=leg,
                idempotency_key_value=idem,
                result="error",
                reason="broker_reported_failure",
                usd_amount=leg_usd(qty, price),
            )
            return PlaceResult(
                ok=False,
                broker=self.spec.name,
                account_id=account_id,
                idempotency_key=idem,
                dry_run=False,
                reason="broker_reported_failure",
                detail=(
                    f"{self.spec.name} trade fn returned "
                    f"{trade_result if trade_result in (False, None) else type(trade_result).__name__}"
                    " (order not placed)"
                ),
            )

        self.core.record_leg_outcome(
            token=confirmation_token,
            intent=intent,
            leg=leg,
            idempotency_key_value=idem,
            result="ok",
            usd_amount=leg_usd(qty, price),
        )
        return PlaceResult(
            ok=True,
            broker=self.spec.name,
            account_id=account_id,
            idempotency_key=idem,
            dry_run=False,
            detail="placed",
        )
