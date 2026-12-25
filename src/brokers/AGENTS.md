# BROKERS KNOWLEDGE BASE

**Location:** `src/brokers/`
**Modules:** 13 broker adapters + shared infrastructure

## OVERVIEW
Multi-broker integration layer. Every broker is one `BrokerSpec` in
`registry.py`; callers reach a broker's functions only through the registry,
which adds the session and the rate limit. Root AGENTS.md conventions apply;
this file captures broker-only contracts, registration, and edge cases.

## STRUCTURE
```
src/brokers/
├── registry.py          # SINGLE SOURCE OF TRUTH: one BrokerSpec per broker, lazy "module:symbol" refs, the call wrapper (ADR 0004)
├── session_manager.py   # One login per broker per process: payload / None (not configured) / BrokerLoginFailed
├── errors.py            # BrokerLoginFailed
├── base.py              # http_client, RateLimiter (per-spec rate_limit), APICache, retry_operation (transient only), HttpStatusError, qty helpers, broker_event
├── holdings.py          # The one reader of the holdings shape (positions, quantity_by_account)
├── accounts.py          # The blind-account placeholder: BLIND_ACCOUNT_ID, is_blind
├── browser_utils.py     # zendriver helpers + BrowserBrokerClient (Chase, Wells Fargo)
├── robinhood.py         # SDK: robin_stocks (module-global auth); account-scoped
├── schwab.py            # SDK: schwab-py (OAuth, token file in tokens/)
├── tastytrade.py        # SDK: tastytrade; account-scoped
├── tastytrade_setup.py  # TastyTrade's guided OAuth setup (BrokerSpec.setup)
├── firstrade.py         # SDK: firstrade (sub-$1 orders are limit orders, 100-share minimum buy)
├── bbae.py              # SDK: bbae_invest_api (CAPTCHA/OTP login via interaction.ask)
├── tradier.py           # REST over http_client
├── fennel.py            # REST, personal access token; account-scoped
├── public.py            # REST, API secret -> cached access token
├── webull.py            # Official OpenAPI: HMAC-SHA256 signed key + trade token, one or more logins
├── sofi.py              # HTTP via curl_cffi; browser once per process to log in
├── fidelity.py          # HTTP via curl_cffi; browser only for login (push or fidelity-login) and token re-harvest
├── wellsfargo.py        # Browser automation: WellsFargoClient(BrowserBrokerClient)
└── chase.py             # Browser automation: ChaseClient(BrowserBrokerClient)
```

## BROKER CONTRACT
Every broker function takes its **session first**: the payload its session
getter returned. Callers never pass it; they call
`registry.resolve_trade/holdings/validate(name)`, whose wrapper fetches the
session, returns the skip value when the broker is not configured (`None`;
`(None, "")` for validate), raises `BrokerLoginFailed` when its login failed,
spends one rate-limit slot, then calls the function.

| Function | Signature | Returns |
|----------|-----------|---------|
| `get_{broker}_session` | `()` | the session payload; `None` when not configured; **raises** when the login failed |
| `{broker}Trade` | `(session, side, qty, ticker, price)`, plus `account_id` when account-scoped | `True` placed, `False` definitely not placed; **raises** when the outcome is unknown (e.g. a timeout after submit). The engine records anything but `True` (a `False` or a stray `None`) as not placed, and an exception as `broker_sdk_failure` |
| `{broker}GetHoldings` | `(session, ticker=None)` | `{account_id: [position, ...]}`, `{}` when nothing is held; **raises** when any account cannot be read |
| `{broker}Validate` (optional) | `(session, side, qty, ticker, price)` | `(True, "")` or `(False, reason)`; **raises** when the check itself fails (the engine's pre-flight reports it) |

**Trade outcomes today.** The `Trade` row is the contract new code must meet; most
existing brokers do not fully meet it yet. Robinhood, Tradier, Public, Firstrade, Schwab,
Webull, BBAE, Fennel and SoFi catch an exception raised while placing and
report that account as not placed (`False`, or out of `success_count > 0`), so a `False`
from them can still be an order that went through. Chase and Wells Fargo delegate to
`BrowserBrokerClient.trade`, whose `_trade_impl` still returns `False` for some
post-submit outcomes (see `docs/refactor/untangle-log.md`). TastyTrade lets a
placement exception propagate, and Fidelity raises `FidelityOrderAmbiguous` for an
unknown outcome.

A position is a dict with `symbol` and `quantity`, plus optional
`cost_basis`, `current_value`, `price` (see `holdings.py`). Never return a
short holdings map for a partial read: the post-split sweep reads a missing
account as 0 shares.

Broker functions do **not** call the rate limiter; the wrapper does. The one
exception is a spec with `paces_own_requests=True` (Webull), whose module
spends a slot per request because one call can send several.

## ADDING A NEW BROKER (one registration point — ADR 0004)
1. `src/brokers/{broker}.py`: the session getter, Trade, GetHoldings and
   optionally Validate, to the contract above.
2. `src/brokers/registry.py`: add ONE `BrokerSpec(...)` to `_SPECS` with
   `name`, `credentials` (each `Credential` is also the setup prompt),
   `rate_limit`, the lazy refs (`trade`, `holdings`, `session_getter`,
   optional `validate`, `authenticate`, `health`, `setup`) and flags.
   `session_key` is derived (`name.lower()`); the session getter must be
   `brokers.<session_key>:get_<session_key>_session`.
3. Add the broker to `rsa_domain/sweep.py` `BROKER_PROFILES` and, if chat
   recaps name it, `rsa_domain/recap.py` `BROKER_ALIAS_MAP` (tests hold both
   to the registry).

Nothing else registers a broker: the session manager, rate limiter, setup
wizard, CLI/TUI and the agentic router all derive from the registry.

## ACCOUNT SCOPING
- `account_scoped=True` (Robinhood, TastyTrade, Fennel): the engine sends one leg per
  real account id and the trade function places exactly one order for its
  required `account_id`. It is one flag on purpose: the per-account legs and
  the one-order trade fn are one fact, and set apart they placed N*N orders
  (legs into a fanning fn) or left a placement with no account to record it
  under (a blind leg into a scoped fn). Flip it in the same commit that gives
  the trade fn its `account_id` kwarg and the session its `account_ids`.
- Every other broker gets one "blind" leg (`accounts.BLIND_ACCOUNT_ID`) and
  fans out across its own accounts. Test for the placeholder with
  `accounts.is_blind`, never a string literal.

## IMPLEMENTATION CATEGORIES

**SDK-based** (Robinhood, Schwab, TastyTrade, Firstrade, BBAE):
- Wrap blocking calls: `await asyncio.to_thread(sdk.method, args)`.
- Build an order once (`_build_order` / `_prepare_order`) and use it in both
  Trade and Validate, so Validate checks what Trade sends.

**REST** (Tradier, Fennel, Public, Webull):
- Use the shared `http_client` from `base.py`; never create a client.
- `retry_operation` retries only transient failures (network, timeout, 5xx,
  429); raise `HttpStatusError` so a status is visible to it.

**Browser** (Wells Fargo, Chase per call; SoFi, Fidelity for login only):
- `BrowserBrokerClient` gives one lazily-started browser per process, a trade
  lock, and an order timeout that starts after the login.
- Use `browser_utils.create_browser()` and `navigate_and_wait()`; `HEADLESS`
  and `BROWSER_PATH` configure the browser.
- Ask the operator through `interaction.ask`, never `input()`; an unattended
  process raises `InteractionRequired`.

## SPECIAL CASES

**Webull**: Official OpenAPI over the shared `http_client`. Requests are
HMAC-SHA256 signed and also need an `x-access-token` trade token, minted by
`./stockshotgun webull-token` and cached per login in
`tokens/webull_openapi_<name>.json`. Several logins live in
`WEBULL_PROFILES`; every request carries its login's profile. A login that
fails while another works is in `session["failed"]`, and holdings then raise.

**BBAE**: `_login_broker` (CAPTCHA and emailed code via `interaction.ask`)
and the holdings helper live in `bbae.py`.

**Robinhood**: `robin_stocks` keeps auth in module globals; the session
payload is `{"authenticated": True, "account_ids": [...]}`. The login is
verified (`rh.login` swallows a failed device approval) and tried once.

**Public**: after a 401, `_fresh_token` mints a new access token (the cached
one is the one Public refused). An order is resent once: a 401 means nothing
was placed.

**SoFi**: a 401/403 drops the cached cookies so the next call logs in again.
An order POST is never resent.

**Fidelity**: the cookie jar is the credential; the session is
`{"session": FidelitySession}`. A dead session logs in headlessly at most once
per process, with `FIDELITY_USER`/`FIDELITY_PASS` and a push the operator
approves in the Fidelity app; any other outcome raises and tells the operator
to run `./stockshotgun fidelity-login`.

**Schwab**: OAuth via `schwab-py` `easy_client`, token file in `tokens/`.

## THREAD SAFETY
- `RateLimiter`, `APICache`, `BrokerSessionManager`: shared state behind a
  `threading.Lock` (Python 3.14 no-GIL ready); the session manager adds a
  per-broker `asyncio.Lock` around the login.
