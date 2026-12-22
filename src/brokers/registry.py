"""Single source of truth for broker identity, metadata, and function bindings.

See ``docs/adr/0004-broker-registry-single-source.md``.

This module is **pure data + a lazy resolver**. Importing it imports *zero*
broker SDKs: every function a spec names (trade, holdings, validate, session
getter, authenticate, health, setup) is stored as a ``"module:symbol"`` string
and resolved on demand via :func:`importlib`.

Two properties fall out of that:

* A single-broker process (the agentic generic entrypoint
  ``python -m agentic.broker <name>``) resolves only its own broker instead
  of importing all thirteen.
* ``base.py`` and the session manager can import the registry without an
  import cycle through the broker modules.

Every other broker enumeration in the codebase (the session manager, the
rate limiter, setup, the CLI/TUI, the agentic router's spec loader) derives
from :data:`BROKERS` here. A broker's trade/holdings/validate functions are
called through the ``resolve_*`` wrappers, which add the session and the rate
limit (see ``_broker_call``).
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
    credentials: tuple[Credential, ...]
    trade: str  # e.g. "brokers.robinhood:robinTrade"
    holdings: str  # e.g. "brokers.robinhood:robinGetHoldings"
    session_getter: str  # e.g. "brokers.robinhood:get_robinhood_session"
    rate_limit: float  # requests per second, shared by every call to this broker
    validate: Optional[str] = None  # None when the broker has no validate fn
    # True when the broker module spends a rate-limit slot on every request it
    # sends (one call can send several, e.g. an order per account), so the
    # registry wrapper must not spend another one per call.
    paces_own_requests: bool = False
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
    # A guided credential flow `setup` runs in place of prompting for each
    # credential: `() -> bool` (True once the credentials are in os.environ).
    setup: Optional[str] = None
    # A broker whose SDK writes to its own output stream rather than
    # sys.stdout: `(stream) -> restore`, where `restore()` puts the SDK's
    # previous stream back. The TUI routes it into its response panel.
    redirect_output: Optional[str] = None
    # Adapter capabilities, not account permissions. None means unknown (or
    # conditional on the login flow), not a documented lack of support.
    requires_mfa: bool | None = None
    supports_fractional: bool | None = None
    # One flag for the one fact (ADR 0007): this broker places per account.
    # True means three things at once, which is why they are not separate
    # flags: the trade fn accepts an `account_id: str` keyword and, given one,
    # places exactly ONE order for that account (no internal fan-out); the
    # session payload publishes real `account_ids`; and so the engine sends one
    # leg per discovered account, passing each leg its account. False is an
    # account-blind broker: one blind leg, which its trade fn places across
    # every account itself. Split, the two halves made two hazards: per-account
    # legs into a fanning trade fn place N^2 live orders, and blind legs into a
    # scoped broker leave no account to record a placement under.
    # A real (non-blind) account leg on a blind broker fails loudly
    # (`reason="account_scoped_dispatch_unsupported"`); setting this for a
    # trade fn without the kwarg is a TypeError at dispatch, and
    # `test_registry_specs_are_account_scoped_exactly_when_the_trade_fn_takes_an_account`
    # holds every registry spec to its trade fn's signature.
    account_scoped: bool = False
    # An operator switch to take a broker out of every default fan-out while
    # keeping its code and credentials; no broker is switched off today.
    enabled: bool = True
    notes: str = ""
    # Opt in only when the adapter raises on every unknown post-submit outcome.
    definitive_refusal: bool = False
    auth_method: str = "unknown"
    supports_pre_market: bool | None = None
    # Fresh cash, five-day trade count and symbol quantity for a named account.
    account_snapshot: str | None = None

    @property
    def session_key(self) -> str:
        """Where the session manager keeps this broker's session."""
        return self.name.lower()

    @property
    def env_vars(self) -> tuple[str, ...]:
        """The required credential env vars."""
        return tuple(c.env for c in self.credentials if c.required)

    def missing_credentials(self, getenv: Callable[[str], Optional[str]] = os.getenv) -> list[str]:
        """Required env vars that are unset; empty when an alternative set is complete."""
        if any(all(getenv(v) for v in alt) for alt in self.credential_alternatives):
            return []
        return [v for v in self.env_vars if not getenv(v)]


# Canonical broker order. Dict insertion order carries it, so this tuple is the
# order the router fans out in.
_SPECS: tuple[BrokerSpec, ...] = (
    BrokerSpec(
        name="Robinhood",
        credentials=(
            Credential("ROBINHOOD_USER", "Username"),
            Credential("ROBINHOOD_PASS", "Password"),
            Credential("ROBINHOOD_MFA", "MFA"),
        ),
        trade="brokers.robinhood:robinTrade",
        holdings="brokers.robinhood:robinGetHoldings",
        validate="brokers.robinhood:robinValidate",
        session_getter="brokers.robinhood:get_robinhood_session",
        redirect_output="brokers.robinhood:redirect_output",
        rate_limit=5,  # conservative
        auth_method="username_password",
        requires_mfa=True,
        # `robinTrade` takes `account_id`, places exactly one order for it and
        # refuses an id absent from the login; `get_robinhood_session` publishes
        # real `account_ids` (a bare bool fails `session_manager_accounts`'
        # isinstance(dict) guard and degrades to the blind placeholder).
        account_scoped=True,
        notes="Username/password + MFA; account-scoped dispatch (ADR 0007)",
    ),
    BrokerSpec(
        name="Tradier",
        credentials=(
            Credential("TRADIER_ACCESS_TOKEN", "Access Token"),
        ),
        trade="brokers.tradier:tradierTrade",
        holdings="brokers.tradier:tradierGetHoldings",
        validate="brokers.tradier:tradierValidate",
        session_getter="brokers.tradier:get_tradier_session",
        rate_limit=2,  # 120 per minute
        auth_method="api_token",
        requires_mfa=False,
        notes="API-token auth",
    ),
    BrokerSpec(
        name="TastyTrade",
        credentials=(
            Credential("TASTY_CLIENT_ID", "OAuth Client ID", required=False),
            Credential("TASTY_CLIENT_SECRET", "OAuth Client Secret"),
            Credential("TASTY_REFRESH_TOKEN", "OAuth Refresh Token"),
        ),
        trade="brokers.tastytrade:tastyTrade",
        account_scoped=True,
        account_snapshot="brokers.tastytrade:tastyAccountSnapshot",
        holdings="brokers.tastytrade:tastyGetHoldings",
        validate="brokers.tastytrade:tastyValidate",
        setup="brokers.tastytrade_setup:setup_tastytrade",
        session_getter="brokers.tastytrade:get_tastytrade_session",
        rate_limit=10,
        auth_method="oauth2",
        requires_mfa=False,  # The adapter uses a refresh token.
        supports_fractional=True,
        notes="OAuth 2.0 refresh token",
    ),
    BrokerSpec(
        name="Public",
        credentials=(
            Credential("PUBLIC_API_SECRET", "API Secret Key"),
        ),
        trade="brokers.public:publicTrade",
        validate="brokers.public:publicValidate",
        holdings="brokers.public:publicGetHoldings",
        session_getter="brokers.public:get_public_session",
        rate_limit=20,
        auth_method="api_secret",
        requires_mfa=False,
        notes="API secret exchanged for an access token; sells restricted to regular hours",
    ),
    BrokerSpec(
        name="Firstrade",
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
        auth_method="username_password",
        requires_mfa=True,
        notes="Username/password + MFA",
    ),
    BrokerSpec(
        name="Fennel",
        credentials=(
            Credential("FENNEL_ACCESS_TOKEN", "Personal Access Token (from Fennel Dashboard)"),
        ),
        trade="brokers.fennel:fennelTrade",
        holdings="brokers.fennel:fennelGetHoldings",
        session_getter="brokers.fennel:get_fennel_session",
        rate_limit=10,
        auth_method="personal_access_token",
        requires_mfa=False,
        # `fennelTrade` takes an optional `account_id` and, when given one,
        # places exactly ONE order for that account, so each leg is one gated,
        # audited live order.
        account_scoped=True,
        notes="Personal access token",
    ),
    BrokerSpec(
        name="Schwab",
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
        auth_method="oauth2",
        notes="OAuth 2.0; token cached in tokens/",
    ),
    BrokerSpec(
        name="BBAE",
        credentials=(
            Credential("BBAE_USER", "Username"),
            Credential("BBAE_PASS", "Password"),
        ),
        trade="brokers.bbae:bbaeTrade",
        holdings="brokers.bbae:bbaeGetHoldings",
        validate="brokers.bbae:bbaeValidate",
        session_getter="brokers.bbae:get_bbae_session",
        rate_limit=5,  # conservative
        auth_method="username_password",
        notes="May require CAPTCHA/OTP",
    ),
    BrokerSpec(
        name="SoFi",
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
        auth_method="browser_login",
        notes="Username/password; optional TOTP",
    ),
    BrokerSpec(
        name="Webull",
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
        paces_own_requests=True,  # webull._request, per signed request
        credential_alternatives=(("WEBULL_PROFILES",),),
        authenticate="brokers.webull:webullAuthenticate",
        health="brokers.webull:webullHealth",
        auth_method="signed_key_and_trade_token",
        requires_mfa=True,  # SMS when minting the trade token.
        supports_pre_market=True,
        notes="Verified trade token required; extended hours need a limit order and session ALL",
    ),
    BrokerSpec(
        name="WellsFargo",
        credentials=(
            Credential("WELLSFARGO_USER", "Username"),
            Credential("WELLSFARGO_PASS", "Password"),
        ),
        trade="brokers.wellsfargo:wellsfargoTrade",
        holdings="brokers.wellsfargo:wellsfargoGetHoldings",
        session_getter="brokers.wellsfargo:get_wellsfargo_session",
        rate_limit=5,  # conservative
        authenticate="brokers.wellsfargo:wellsfargoAuthenticate",
        auth_method="browser_login",
        notes="Browser automation via Zendriver",
    ),
    BrokerSpec(
        name="Chase",
        credentials=(
            Credential("CHASE_USER", "Username"),
            Credential("CHASE_PASS", "Password"),
        ),
        trade="brokers.chase:chaseTrade",
        holdings="brokers.chase:chaseGetHoldings",
        session_getter="brokers.chase:get_chase_session",
        rate_limit=5,  # conservative (browser automation)
        authenticate="brokers.chase:chaseAuthenticate",
        auth_method="browser_login",
        notes="Browser automation",
    ),
    BrokerSpec(
        name="Fidelity",
        definitive_refusal=True,
        credentials=(
            Credential("FIDELITY_USER", "Username (for logins: headless push and fidelity-login)", required=False),
            Credential("FIDELITY_PASS", "Password (for logins: headless push and fidelity-login)", required=False),
        ),
        trade="brokers.fidelity:fidelityTrade",
        holdings="brokers.fidelity:fidelityGetHoldings",
        validate="brokers.fidelity:fidelityValidate",
        session_getter="brokers.fidelity:get_fidelity_session",
        rate_limit=2,  # conservative: undocumented web endpoints
        authenticate="brokers.fidelity:fidelityAuthenticate",
        health="brokers.fidelity:fidelityHealth",
        auth_method="browser_login",
        requires_mfa=True,  # login only, not per-order
        supports_fractional=True,  # metadata only; RSA buys 1 whole share
        # Deliberately False: Fidelity is a genuine multi-account broker at the
        # order layer (`placeOrder` carries a per-request `acctNum`), but the
        # holdings read takes every account in ONE body and `fidelityTrade` has
        # no `account_id` kwarg. It stays account-blind until it takes one and
        # places a single order per call (`specs/fidelity-broker-integration.md`).
        account_scoped=False,
        notes=(
            "HTTP-first via curl_cffi; browser only for login and token re-harvest. "
            "account_scoped deliberately False in v1 — "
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


def capabilities(broker: BrokerSpec | str) -> dict[str, Any]:
    """Static, public metadata is available even when a broker failed to load."""
    spec = get(broker) if isinstance(broker, str) else broker
    return {
        "auth_method": spec.auth_method if spec else "unknown",
        "requires_mfa": spec.requires_mfa if spec else None,
        "supports_fractional": spec.supports_fractional if spec else None,
        "supports_pre_market": spec.supports_pre_market if spec else None,
        "notes": spec.notes if spec else "",
    }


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


_call_cache: dict[tuple[str, str, str], Callable[..., Any]] = {}


def _broker_call(spec: BrokerSpec, ref: str, skipped: Any = None) -> Callable[..., Any]:
    """A broker operation as callers see it: the broker's session, one
    rate-limit slot (unless the broker paces each request itself), then the
    call.

    Broker functions take their session as the first argument. Every
    trade/holdings/validate call goes through here, whichever surface makes
    it, so the limit is paid exactly once and a broker that is not configured
    is skipped in one place (returning `skipped`) rather than in each
    function. A broker whose login failed raises `BrokerLoginFailed` from
    here, so the caller records an error, never a skip.
    """
    key = (spec.name, ref, repr(skipped))
    cached = _call_cache.get(key)
    if cached is not None:
        return cached
    fn = _resolve(ref)

    @functools.wraps(fn)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        from brokers.base import rate_limiter
        from brokers.session_manager import session_manager

        session = await session_manager.get_session(spec.name)
        if session is None:
            print(f"No {spec.name} credentials supplied, skipping")
            return skipped
        if not spec.paces_own_requests:
            await rate_limiter.wait_if_needed(spec.name, spec.rate_limit)
        return await fn(session, *args, **kwargs)

    wrapped.__signature__ = _without_first_param(fn)  # type: ignore[attr-defined]
    _call_cache[key] = wrapped
    return wrapped


def _without_first_param(fn: Callable[..., Any]) -> Any:
    import inspect

    sig = inspect.signature(fn)
    return sig.replace(parameters=list(sig.parameters.values())[1:])


def resolve_account_snapshot(name: str) -> Callable[..., Any] | None:
    spec = get(name)
    if spec is None or not spec.account_snapshot:
        return None
    return _broker_call(spec, spec.account_snapshot)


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


def resolve_authenticate(name: str) -> Optional[Callable[..., Awaitable[tuple[bool, str]]]]:
    """Resolve a broker's interactive-auth hook, or ``None`` if it needs none."""
    ref = _spec_or_raise(name).authenticate
    return _resolve(ref) if ref else None


def resolve_health(name: str) -> Optional[Callable[..., Awaitable[Any]]]:
    """Resolve a broker's readiness probe, or ``None`` if credentials suffice."""
    ref = _spec_or_raise(name).health
    return _resolve(ref) if ref else None


def resolve_setup(name: str) -> Optional[Callable[[], bool]]:
    """Resolve a broker's guided credential flow, or ``None`` when setup just
    prompts for each credential."""
    ref = _spec_or_raise(name).setup
    return _resolve(ref) if ref else None


def resolve_redirect_output(name: str) -> Optional[Callable[[Any], Callable[[], None]]]:
    """Resolve a broker's SDK-output redirect, or ``None`` when its SDK
    prints to sys.stdout like everything else."""
    ref = _spec_or_raise(name).redirect_output
    return _resolve(ref) if ref else None
