"""Single source of truth for broker identity, metadata, and function bindings.

See ``docs/adr/0004-broker-registry-single-source.md``.

This module is **pure data + a lazy resolver**. Importing it imports *zero*
broker SDKs: trade/holdings/validate/session-getter references are stored as
``"module:symbol"`` strings and resolved on demand via :func:`importlib`.

Two properties fall out of that:

* A single-broker process (the agentic generic entrypoint
  ``python -m agentic.broker <name>``) can resolve only its own broker instead
  of importing all thirteen — the per-broker isolation ADR 0003 promised.
* It sidesteps the ``base.py`` <-> broker-module circular import that the old
  five-registry duplication existed to dodge: the registry never imports the
  broker modules at module load, so it can live alongside ``BrokerConfig``
  without a cycle.

Every other broker enumeration in the codebase (``BrokerConfig``, the session
manager, the TUI broker map, the agentic router's spec loader) derives from
:data:`BROKERS` here.
"""

from __future__ import annotations

import functools
import importlib
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional


@dataclass(frozen=True)
class Credential:
    """One environment variable a broker reads, and what to call it when asking."""

    env: str
    label: str
    required: bool = True


@dataclass(frozen=True)
class BrokerSpec:
    """Pure-data description of one broker. MCP-agnostic by design.

    Function bindings are lazy ``"module:symbol"`` strings, never live objects,
    so constructing/holding a ``BrokerSpec`` never imports broker code. Resolve
    them through the module-level ``resolve_*`` helpers.
    """

    name: str
    session_key: str
    credentials: tuple[Credential, ...]
    trade: str  # e.g. "brokers.robinhood:robinTrade"
    holdings: str  # e.g. "brokers.robinhood:robinGetHoldings"
    session_getter: str  # e.g. "brokers.robinhood:get_robinhood_session"
    rate_limit: float  # requests per second, shared by every call to this broker
    validate: Optional[str] = None  # None when the broker has no validate fn
    # Env-var sets that each satisfy the credential check on their own, in place
    # of the required credentials (Webull's multi-login WEBULL_PROFILES).
    credential_alternatives: tuple[tuple[str, ...], ...] = ()
    # Brokers that need an interactive or out-of-band step (a real browser
    # login, a token minted by a separate command) before they can trade.
    # `async (session, progress=None) -> (ok: bool, message: str)`.
    authenticate: Optional[str] = None
    # Readiness beyond credentials, for `health`:
    # `async (mock: bool) -> (ready, details: dict, summary_lines: list[str])`.
    health: Optional[str] = None
    requires_mfa: bool = False
    supports_fractional: bool = False
    # True only for brokers whose TRADE FN can place on one specific account
    # per leg AND whose session payload exposes real per-account ids for
    # fan-out. The execution layer maps this flag to the
    # session_manager_accounts discovery closure (one leg per account_id);
    # everyone else fans out a single "primary" leg. Pair this with
    # `account_scoped_trade=True` (below) — a trade fn that is still
    # account-blind (`TradeFn(side, qty, ticker, price)`, no account
    # parameter) must NOT be paired with `multi_account=True`: per-account
    # legs on an account-blind fn multiply orders (N accounts -> N legs x
    # internal fan-out = N^2 live orders; final-review C1). Fennel is the
    # first (and, today, only) broker with both flags True — see its entry
    # below. Kept as a flag so this module imports no execution internals.
    multi_account: bool = False
    # True only when the resolved TRADE FN accepts an `account_id: str`
    # keyword arg and, when given one, places exactly ONE order for that
    # account (no internal fan-out over other accounts). The execution
    # layer (`execution/in_process.py:place_at_broker`) passes
    # `account_id=<leg's account>` to the trade fn ONLY when this flag is
    # True — every other (blind) trade fn is still called
    # `trade_fn(side, qty, ticker, price)` with no account kwarg, so
    # flipping this on for a broker whose trade fn doesn't accept the kwarg
    # is a hard TypeError at dispatch time, not a silent double-buy. A real
    # (non-"primary") account-id leg on a spec with this flag False fails
    # loudly instead of dispatching blind
    # (`reason="account_scoped_dispatch_unsupported"`). Fennel completed
    # this migration (ADR 0006 completion, P1 fix) — its trade fn now takes
    # an optional `account_id` kwarg and places a single order per call when
    # given one. Every other broker's trade fn remains account-blind, so
    # this stays False for all of them until they migrate the same way.
    account_scoped_trade: bool = False
    enabled: bool = True
    notes: str = ""

    @property
    def env_vars(self) -> tuple[str, ...]:
        """The required credential env vars."""
        return tuple(c.env for c in self.credentials if c.required)

    def missing_credentials(self, getenv: Callable[[str], Optional[str]] = os.getenv) -> list[str]:
        """Required env vars that are unset; empty when an alternative set is complete."""
        if any(all(getenv(v) for v in alt) for alt in self.credential_alternatives):
            return []
        return [v for v in self.env_vars if not getenv(v)]


# Canonical broker order — matches the historical order across the old
# registries (BrokerConfig.BROKERS, ALL_BROKER_SUBPACKAGES). Insertion order is
# preserved by dict, so this list defines the order the router fans out in.
_SPECS: tuple[BrokerSpec, ...] = (
    BrokerSpec(
        name="Robinhood",
        session_key="robinhood",
        credentials=(
            Credential("ROBINHOOD_USER", "Username"),
            Credential("ROBINHOOD_PASS", "Password"),
            Credential("ROBINHOOD_MFA", "MFA"),
        ),
        trade="brokers.robinhood:robinTrade",
        holdings="brokers.robinhood:robinGetHoldings",
        validate="brokers.robinhood:robinValidate",
        session_getter="brokers.robinhood:get_robinhood_session",
        rate_limit=5,  # conservative
        requires_mfa=True,
        # Step 3 of specs/account-scoped-brokers.md -- THE SWITCH. Both flags
        # flip together, never singly: `multi_account=True` alone against an
        # account-blind trade fn would place N accounts x N legs = N**2 live
        # orders (final-review C1). Preconditions met 2026-09-03:
        #   step 1 -- `robinTrade` takes `account_id` and places exactly one
        #             order for it, refusing an id absent from the login
        #             rather than falling back to a blind fan-out;
        #   step 2 -- `get_robinhood_session` publishes real `account_ids`
        #             (was the bare bool `True`, which failed
        #             `session_manager_accounts`' isinstance(dict) guard and
        #             silently degraded to the "primary" placeholder).
        # Revert by deleting these two lines.
        multi_account=True,
        account_scoped_trade=True,
        notes="Username/password + MFA; account-scoped dispatch (ADR 0007)",
    ),
    BrokerSpec(
        name="Tradier",
        session_key="tradier",
        credentials=(
            Credential("TRADIER_ACCESS_TOKEN", "Access Token"),
        ),
        trade="brokers.tradier:tradierTrade",
        holdings="brokers.tradier:tradierGetHoldings",
        validate="brokers.tradier:tradierValidate",
        session_getter="brokers.tradier:get_tradier_session",
        rate_limit=2,  # 120 per minute
        notes="API-token auth",
    ),
    BrokerSpec(
        name="TastyTrade",
        session_key="tastytrade",
        credentials=(
            Credential("TASTY_CLIENT_ID", "OAuth Client ID", required=False),
            Credential("TASTY_CLIENT_SECRET", "OAuth Client Secret"),
            Credential("TASTY_REFRESH_TOKEN", "OAuth Refresh Token"),
        ),
        trade="brokers.tastytrade:tastyTrade",
        holdings="brokers.tastytrade:tastyGetHoldings",
        validate="brokers.tastytrade:tastyValidate",
        session_getter="brokers.tastytrade:get_tastytrade_session",
        rate_limit=10,
        notes="Username/password",
    ),
    BrokerSpec(
        name="Public",
        session_key="public",
        credentials=(
            Credential("PUBLIC_API_SECRET", "API Secret Key"),
        ),
        trade="brokers.public:publicTrade",
        holdings="brokers.public:publicGetHoldings",
        session_getter="brokers.public:get_public_session",
        rate_limit=20,
        notes="API-token auth",
    ),
    BrokerSpec(
        name="Firstrade",
        session_key="firstrade",
        credentials=(
            Credential("FIRSTRADE_USER", "Username"),
            Credential("FIRSTRADE_PASS", "Password"),
            Credential("FIRSTRADE_MFA", "MFA Secret"),
        ),
        trade="brokers.firstrade:firstradeTrade",
        holdings="brokers.firstrade:firstradeGetHoldings",
        validate="brokers.firstrade:firstradeValidate",
        session_getter="brokers.firstrade:get_firstrade_session",
        rate_limit=5,  # conservative
        requires_mfa=True,
        notes="Username/password + MFA",
    ),
    BrokerSpec(
        name="Fennel",
        session_key="fennel",
        credentials=(
            Credential("FENNEL_ACCESS_TOKEN", "Personal Access Token (from Fennel Dashboard)"),
        ),
        trade="brokers.fennel:fennelTrade",
        holdings="brokers.fennel:fennelGetHoldings",
        session_getter="brokers.fennel:get_fennel_session",
        rate_limit=10,
        # ADR 0006 completion (P1 fix): `fennelTrade` now accepts an
        # optional `account_id` kwarg (`brokers/fennel.py`) and, when given
        # one, places exactly ONE order for that account instead of looping
        # over every session account_id. That closes the enforcement-
        # accounting gap where `propose_order` gated ONE "primary" leg while
        # the broker call placed N live orders (N = account count) — every
        # safety number (estimate, per-order/daily limits, audit) was
        # understated by N. `multi_account=True` now drives real per-account
        # leg discovery (`make_session_accounts_fn`) and
        # `account_scoped_trade=True` tells `place_at_broker` to dispatch
        # each leg with its own `account_id` — one gated leg per live order,
        # 1:1. (Previously pinned `multi_account=False` + internal fan-out
        # as a stopgap; that shape is retired — see
        # `test_multi_account_discovery.py`'s superseded golden.)
        multi_account=True,
        account_scoped_trade=True,
        notes="Personal access token",
    ),
    BrokerSpec(
        name="Schwab",
        session_key="schwab",
        credentials=(
            Credential("SCHWAB_API_KEY", "API Key"),
            Credential("SCHWAB_API_SECRET", "API Secret"),
            Credential("SCHWAB_CALLBACK_URL", "Callback URL"),
            Credential("SCHWAB_TOKEN_PATH", "Token Path"),
        ),
        trade="brokers.schwab:schwabTrade",
        holdings="brokers.schwab:schwabGetHoldings",
        validate="brokers.schwab:schwabValidate",
        session_getter="brokers.schwab:get_schwab_session",
        rate_limit=5,  # conservative
        notes="OAuth 2.0; token cached in tokens/",
    ),
    BrokerSpec(
        name="BBAE",
        session_key="bbae",
        credentials=(
            Credential("BBAE_USER", "Username"),
            Credential("BBAE_PASS", "Password"),
        ),
        trade="brokers.bbae:bbaeTrade",
        holdings="brokers.bbae:bbaeGetHoldings",
        validate="brokers.bbae:bbaeValidate",
        session_getter="brokers.bbae:get_bbae_session",
        rate_limit=5,  # conservative
        notes="May require CAPTCHA/OTP",
    ),
    BrokerSpec(
        name="SoFi",
        session_key="sofi",
        credentials=(
            Credential("SOFI_USER", "Username"),
            Credential("SOFI_PASS", "Password"),
            Credential("SOFI_TOTP", "TOTP Secret (press ENTER to skip)", required=False),
        ),
        trade="brokers.sofi:sofiTrade",
        holdings="brokers.sofi:sofiGetHoldings",
        validate="brokers.sofi:sofiValidate",
        session_getter="brokers.sofi:get_sofi_session",
        rate_limit=5,  # conservative
        authenticate="brokers.sofi:sofiAuthenticate",
        notes="Username/password",
    ),
    BrokerSpec(
        name="Webull",
        session_key="webull",
        credentials=(
            Credential("WEBULL_APP_KEY", "App Key (from OpenAPI Management)"),
            Credential("WEBULL_APP_SECRET", "App Secret (from OpenAPI Management)"),
            Credential("WEBULL_PROFILES", "Profiles JSON (multi-login; overrides the single key pair): [{\"name\":\"main\",\"app_key\":\"...\",\"app_secret\":\"...\"}]", required=False),
            Credential("WEBULL_API_REGION", "Region (default us)", required=False),
            Credential("WEBULL_TRADING_SESSION", "Trading session CORE/ALL/NIGHT (default ALL; non-CORE needs a limit order)", required=False),
            Credential("WEBULL_API_ACCOUNT_IDS", "Account ID(s), comma-separated (all accounts if omitted)", required=False),
        ),
        trade="brokers.webull:webullTrade",
        holdings="brokers.webull:webullGetHoldings",
        validate="brokers.webull:webullValidate",
        session_getter="brokers.webull:get_webull_session",
        rate_limit=1,  # official OpenAPI order limit is 1/s
        credential_alternatives=(("WEBULL_PROFILES",),),
        authenticate="brokers.webull:webullAuthenticate",
        health="brokers.webull:webullHealth",
        notes="Official signed-key OpenAPI; needs a verified trade token",
    ),
    BrokerSpec(
        name="WellsFargo",
        session_key="wellsfargo",
        credentials=(
            Credential("WELLSFARGO_USER", "Username"),
            Credential("WELLSFARGO_PASS", "Password"),
        ),
        trade="brokers.wellsfargo:wellsfargoTrade",
        holdings="brokers.wellsfargo:wellsfargoGetHoldings",
        session_getter="brokers.wellsfargo:get_wellsfargo_session",
        rate_limit=5,  # conservative
        authenticate="brokers.wellsfargo:wellsfargoAuthenticate",
        notes="Browser automation via Zendriver",
    ),
    BrokerSpec(
        name="Chase",
        session_key="chase",
        credentials=(
            Credential("CHASE_USER", "Username"),
            Credential("CHASE_PASS", "Password"),
        ),
        trade="brokers.chase:chaseTrade",
        holdings="brokers.chase:chaseGetHoldings",
        session_getter="brokers.chase:get_chase_session",
        rate_limit=5,  # conservative (browser automation)
        authenticate="brokers.chase:chaseAuthenticate",
        notes="Browser automation",
    ),
    BrokerSpec(
        name="Fidelity",
        session_key="fidelity",
        credentials=(
            Credential("FIDELITY_USER", "Username (used by fidelity-login only)", required=False),
            Credential("FIDELITY_PASS", "Password (used by fidelity-login only)", required=False),
        ),
        trade="brokers.fidelity:fidelityTrade",
        holdings="brokers.fidelity:fidelityGetHoldings",
        validate="brokers.fidelity:fidelityValidate",
        session_getter="brokers.fidelity:get_fidelity_session",
        rate_limit=2,  # conservative: undocumented web endpoints
        authenticate="brokers.fidelity:fidelityAuthenticate",
        health="brokers.fidelity:fidelityHealth",
        requires_mfa=True,  # login only, not per-order
        supports_fractional=True,  # metadata only; RSA buys 1 whole share
        # DELIBERATE v1 CHOICE, not an oversight
        # (`specs/fidelity-broker-integration.md` -> "Registry entry (ADR
        # 0004)"): Fidelity IS a genuine multi-account broker at the order
        # layer — `placeOrder` carries a per-request `acctNum`, so one order
        # targets exactly one account — and `multi_account=True` +
        # `account_scoped_trade=True` is the correct end state. But the
        # holdings read takes every account in ONE body and `fidelityTrade`
        # is account-blind in the registry's terms (no `account_id` kwarg),
        # so the two flags must migrate together, exactly as Fennel's did.
        # Flipping only `multi_account` on an account-blind trade fn is the
        # documented N^2 live-order hazard described on those fields above.
        # Both stay False until the trade fn takes an `account_id` kwarg and
        # places a single order per call.
        multi_account=False,
        account_scoped_trade=False,
        notes=(
            "HTTP-first via curl_cffi; browser only for interactive login. "
            "multi_account/account_scoped_trade deliberately False in v1 — "
            "see specs/fidelity-broker-integration.md"
        ),
    ),
)

# Name -> BrokerSpec, in canonical order.
BROKERS: dict[str, BrokerSpec] = {spec.name: spec for spec in _SPECS}


# --- Queries (pure, import nothing) ---------------------------------------


def get(name: str) -> Optional[BrokerSpec]:
    """Return the spec for ``name`` (display name), or ``None`` if unknown."""
    return BROKERS.get(name)


def all_specs() -> list[BrokerSpec]:
    """All specs in canonical order, regardless of ``enabled``."""
    return list(BROKERS.values())


def all_names() -> list[str]:
    """All broker display names in canonical order."""
    return list(BROKERS.keys())


def enabled_specs() -> list[BrokerSpec]:
    """Specs with ``enabled=True``, in canonical order."""
    return [s for s in BROKERS.values() if s.enabled]


def enabled_names() -> list[str]:
    """Display names of enabled brokers, in canonical order."""
    return [s.name for s in BROKERS.values() if s.enabled]


# --- Lazy resolution (imports broker modules on demand) -------------------

TradeFn = Callable[[str, float, str, Optional[float]], Awaitable[Any]]
HoldingsFn = Callable[[Optional[str]], Awaitable[Any]]
ValidateFn = Callable[[str, float, str, Optional[float]], Awaitable[Any]]

_resolve_cache: dict[str, Callable[..., Any]] = {}


def _resolve(ref: str) -> Callable[..., Any]:
    """Resolve a ``"module:symbol"`` ref to its callable, caching the result.

    This is the only place broker modules get imported. A bad ref surfaces
    here (at first resolve) rather than at import time; the consistency test
    resolves every ref eagerly so CI catches typos.
    """
    fn = _resolve_cache.get(ref)
    if fn is None:
        module_path, _, symbol = ref.partition(":")
        if not module_path or not symbol:
            raise ValueError(f"malformed broker ref: {ref!r} (want 'module:symbol')")
        module = importlib.import_module(module_path)
        fn = getattr(module, symbol)
        _resolve_cache[ref] = fn
    return fn


def _spec_or_raise(name: str) -> BrokerSpec:
    spec = BROKERS.get(name)
    if spec is None:
        raise KeyError(f"unknown broker: {name!r}")
    return spec


_call_cache: dict[str, Callable[..., Any]] = {}


def _broker_call(spec: BrokerSpec, ref: str, skipped: Any = None) -> Callable[..., Any]:
    """A broker operation as callers see it: the broker's session, one
    rate-limit slot, then the call.

    Broker functions take their session as the first argument. Every
    trade/holdings/validate call goes through here, whichever surface makes
    it, so the limit is paid exactly once and a broker with no session is
    skipped in one place (returning `skipped`) rather than in each function.
    """
    wrapped = _call_cache.get(ref)
    if wrapped is None:
        fn = _resolve(ref)

        @functools.wraps(fn)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            from brokers.base import rate_limiter
            from brokers.session_manager import session_manager

            session = await session_manager.get_session(spec.name)
            if session is None:
                print(f"No {spec.name} credentials supplied, skipping")
                return skipped
            await rate_limiter.wait_if_needed(spec.name, spec.rate_limit)
            return await fn(session, *args, **kwargs)

        wrapped.__signature__ = _without_first_param(fn)  # type: ignore[attr-defined]
        _call_cache[ref] = wrapped
    return wrapped


def _without_first_param(fn: Callable[..., Any]) -> Any:
    import inspect

    sig = inspect.signature(fn)
    return sig.replace(parameters=list(sig.parameters.values())[1:])


def resolve_trade(name: str) -> TradeFn:
    """Resolve a broker's ``Trade`` function."""
    spec = _spec_or_raise(name)
    return _broker_call(spec, spec.trade)


def resolve_holdings(name: str) -> HoldingsFn:
    """Resolve a broker's ``GetHoldings`` function."""
    spec = _spec_or_raise(name)
    return _broker_call(spec, spec.holdings)


def resolve_validate(name: str) -> Optional[ValidateFn]:
    """Resolve a broker's ``Validate`` function, or ``None`` if it has none."""
    spec = _spec_or_raise(name)
    return _broker_call(spec, spec.validate, skipped=(None, "")) if spec.validate else None


def resolve_session_getter(name: str) -> Callable[..., Awaitable[Any]]:
    """Resolve a broker's ``get_<x>_session`` coroutine function."""
    return _resolve(_spec_or_raise(name).session_getter)


def get_broker_function(
    broker_name: str, function_type: str
) -> Optional[Callable[..., Any]]:
    """Resolve a broker's ``"trade"`` / ``"holdings"`` / ``"validate"`` function
    if the broker is enabled, else ``None``.

    Registry-backed replacement for the old ``tui.broker_functions``
    ``get_broker_function``. Returns ``None`` for an unknown or disabled broker,
    or for a ``"validate"`` request on a broker that has no validate function.
    """
    spec = BROKERS.get(broker_name)
    if spec is None or not spec.enabled:
        return None
    if function_type == "trade":
        return resolve_trade(broker_name)
    if function_type == "holdings":
        return resolve_holdings(broker_name)
    if function_type == "validate":
        return resolve_validate(broker_name)
    return None


def broker_functions_map(
    enabled_only: bool = True,
) -> dict[str, dict[str, Callable[..., Any]]]:
    """Build the ``{name: {"trade", "holdings", "validate"?}}`` map the CLI and
    TUI consume (the shape the deleted ``tui.broker_functions.BROKER_CONFIG``
    provided). The ``"validate"`` key is present only for brokers that have a
    validate function. Resolving the refs imports those broker modules, so call
    this from code that is going to dispatch to brokers anyway — not at the top
    of a single-broker process.
    """
    specs = enabled_specs() if enabled_only else all_specs()
    out: dict[str, dict[str, Callable[..., Any]]] = {}
    for spec in specs:
        entry: dict[str, Callable[..., Any]] = {
            "trade": resolve_trade(spec.name),
            "holdings": resolve_holdings(spec.name),
        }
        if spec.validate:
            entry["validate"] = resolve_validate(spec.name)
        out[spec.name] = entry
    return out


def resolve_authenticate(name: str) -> Optional[Callable[..., Awaitable[tuple[bool, str]]]]:
    """Resolve a broker's interactive-auth hook, or ``None`` if it needs none."""
    ref = _spec_or_raise(name).authenticate
    return _resolve(ref) if ref else None


def resolve_health(name: str) -> Optional[Callable[..., Awaitable[Any]]]:
    """Resolve a broker's readiness probe, or ``None`` if credentials suffice."""
    ref = _spec_or_raise(name).health
    return _resolve(ref) if ref else None
