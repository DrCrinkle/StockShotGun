"""Fidelity broker integration — HTTP-first, browser only for login.

Design: ``specs/fidelity-broker-integration.md`` (Accepted 2026-08-29).

Fidelity has no public retail trading API, but its web app is reachable over
plain HTTP once a cookie jar exists. This module therefore does NOT hold a
browser open the way ``wellsfargo.py`` and ``chase.py`` do. It runs a three-rung
escalation ladder:

* **L0** — the hot path. Pure ``curl_cffi`` with ``impersonate="chrome"`` against
  ``tokens/fidelity_cookies.pkl`` plus the CSRF token and positions request body
  cached in ``tokens/fidelity_ctx.json``. Every CLI, TUI, and MCP call takes this
  path. It never constructs a browser.
* **L1** — token re-harvest. Triggered only when L0 sees a ``403`` (or an
  equivalent auth-shaped failure, see ``_should_escalate``) or a ``/prgw/``
  login bounce. Opens ONE headless page, intercepts the outgoing positions
  ``POST`` to re-cache the CSRF token and body template, re-saves the refreshed
  jar, then hands back to L0 for exactly one retry. No credentials involved, so
  it is safe unattended.
* **L2** — human required. If L1 also fails the jar itself is dead. We raise
  :class:`FidelityAuthRequired` telling the operator to run
  ``./stockshotgun fidelity-login``. We **never** fall through to an automated
  login: Fidelity's login issues an MFA challenge and a headless browser has
  nobody to answer it. A silent fall-through would turn "credentials expired"
  into an empty holdings list, and the post-split sweep reads absence of shares
  as a state to act on.

Two conventions in here differ deliberately from the other broker modules, both
for the same reason — *a falsy result from Fidelity must never be mistaken for
"the position is gone"*:

* ``fidelityGetHoldings`` raises on failure instead of returning ``None``. The
  execution engine already handles a raising holdings fn distinctly
  (``{"_error": ...}`` in the sweep path, ``ok: False`` in ``router.get_holdings``),
  whereas ``None`` degrades to an empty per-account map.
* An **ambiguous** order outcome (timeout, connection reset mid-POST) raises
  :class:`FidelityOrderAmbiguous` rather than returning ``False``. ``False`` is
  recorded as ``broker_reported_failure`` — i.e. "the order was not placed" —
  which would be a lie we cannot back up.

Security: both state files live under ``tokens/`` (gitignored) at mode ``600``.
Account numbers, cookie values, and the CSRF token are never logged. Diagnostics
report structural facts only — row counts, status codes, account counts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pickle
import secrets
import string
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from curl_cffi import requests as curl_requests

from .base import broker_event, normalize_qty, rate_limiter

logger = logging.getLogger(__name__)

BROKER_NAME = "Fidelity"

ORIGIN = "https://digital.fidelity.com"
LOGIN_URL = f"{ORIGIN}/prgw/digital/login/full-page"
POSITIONS_PAGE_URL = f"{ORIGIN}/ftgw/digital/portfolio/positions"
POSITIONS_API_URL = f"{ORIGIN}/ftgw/digital/positions/poswebex/api/positions"
POSITIONS_API_PATH = "/ftgw/digital/positions/poswebex/api/positions"
TRADE_PAGE_URL = f"{ORIGIN}/ftgw/digital/trade-equity/index/orderEntry"
PLACE_ORDER_URL = f"{ORIGIN}/ftgw/digital/trade-equity/placeOrder"
# The preview stage. It is what ISSUES the confirmation number: `placeOrder`
# will not accept one we invented. Found by reading the ticket's own bundle,
# which does `baseOrderDetail.confNum = orderConfirmDetail.confNum` -- the client
# copies the value out of a response and never generates it.
PREVIEW_ORDER_URL = f"{ORIGIN}/ftgw/digital/trade-equity/previewSrvc"
# Per-order status by confirmation number. This is the only reliable way to ask
# Fidelity whether an order actually exists: the pending-transactions endpoint
# 500s on replay, and scraping the activity page reads a lazy-loading DOM, which
# undercounts and once made twelve real orders look like ten.
ORDER_STATUS_URL = f"{ORIGIN}/ftgw/digital/trade-equity/orderStatus"
GET_QUOTE_URL = f"{ORIGIN}/ftgw/digital/trade-equity/getquote"

COOKIES_PATH = Path("./tokens/fidelity_cookies.pkl")
CTX_PATH = Path("./tokens/fidelity_ctx.json")

# The host every request in this module targets. Cookies scoped to sibling
# hosts (.ecaap.fidelity.com, .dmt.fidelity.com) do not apply to it and are
# dropped, which also removes most name collisions when the jar is flattened
# into curl_cffi's single dict.
API_HOST = "digital.fidelity.com"

# Fidelity bounces an unauthenticated request into /prgw/ (observed live:
# /prgw/digital/signin/retail). Everything logged-in sits under /ftgw/.
_LOGIN_PATH_MARKERS = ("/prgw/", "/login", "/signin")
_POSITIONS_PAGE_PATH = "/portfolio/positions"

_HTTP_TIMEOUT = 30  # seconds; every outbound call is bounded
_HARVEST_TIMEOUT = 45  # seconds to wait for the intercepted positions POST
_LOGIN_TIMEOUT = 300  # seconds to wait for a human to finish login + MFA

# Only the rows we care about. POSITION_CORE is the core/cash money-market
# sweep, not an equity holding; ACCOUNT/ACCOUNT_TOTAL/SPACER/GRAND_TOTAL are
# grid furniture. Everything else is ignored.
_POSITION_ROW_TYPE = "POSITION"

_L2_MESSAGE = (
    "Fidelity session is dead: the cached cookie jar no longer authenticates and a "
    "headless re-harvest could not recover it. Run `./stockshotgun fidelity-login` "
    "and complete the login (MFA included) at the physical screen. Refusing to "
    "attempt an automated login — Fidelity challenges it and nobody can answer "
    "headlessly."
)


class FidelityError(RuntimeError):
    """Base class for every Fidelity failure this module raises."""


class FidelityAuthRequired(FidelityError):
    """The cookie jar is dead; only an interactive human login can fix it (L2)."""


class FidelityOrderAmbiguous(FidelityError):
    """A placeOrder call neither confirmed nor cleanly failed.

    Raised, never returned as ``False``, because ``False`` is recorded upstream
    as "the order was not placed" — a claim we cannot make when a request timed
    out or the connection dropped mid-flight.
    """


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _num(value: Any) -> float:
    """Coerce a Fidelity grid value to a float, tolerating ``$1,234.56`` strings."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return 0.0
    cleaned = value.strip().replace("$", "").replace(",", "").replace("%", "")
    if cleaned.startswith("(") and cleaned.endswith(")"):  # (1.23) == -1.23
        cleaned = "-" + cleaned[1:-1]
    if not cleaned or cleaned in ("-", "--", "n/a", "N/A"):
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _cell(row: dict[str, Any], *names: str) -> float:
    """Read a numeric grid cell, tolerating Fidelity's wrappers and renames.

    Two live-observed hazards, both of which produced a table of zeroes before
    this existed (2026-08-29):

    * **Values are wrapped.** A numeric cell is ``{"val": 1.23, "disp": "$1.23"}``,
      not a scalar. ``val`` is preferred; ``disp`` is parsed only as a fallback
      because it carries currency symbols and parentheses-negatives.
    * **Column keys are not stable.** The same account returned ``cstBasStk`` /
      ``lstPrStk`` on one call and ``cstBasShr`` / ``cstBasTot`` / ``lstPrc`` on
      the next, because the request body carries the operator's saved column
      configuration. So candidates are tried in order rather than assumed.
    """
    for name in names:
        if name not in row:
            continue
        value = row[name]
        if isinstance(value, dict):
            if value.get("val") is not None:
                return _num(value["val"])
            if value.get("disp") is not None:
                return _num(value["disp"])
            continue
        if value is not None:
            return _num(value)
    return 0.0


def _row_symbol(row: dict[str, Any]) -> str:
    """Ticker for a position row.

    ``sym`` arrives as ``{"name": "ENVB", "cusip": ..., "desc": ...}``. Coercing
    that dict with ``str()`` yields the repr of the whole mapping, which is what
    the first live read produced. For an unlisted security ``name`` is the CUSIP,
    which is the correct identifier to surface rather than a blank.
    """
    sym = row.get("sym")
    if isinstance(sym, dict):
        sym = sym.get("name") or sym.get("cusip") or ""
    return str(sym or "").strip().upper()


def _confirm_messages(section: dict[str, Any], kind: str) -> list[str]:
    """Pull `orderConfirmMessage` entries of one `type` out of a preview/place body."""
    msgs = section.get("orderConfirmMsgs")
    entries = msgs.get("orderConfirmMessage") if isinstance(msgs, dict) else None
    if not isinstance(entries, list):
        return []
    return [
        str(m.get("detail") or m.get("message") or "")
        for m in entries
        if isinstance(m, dict) and str(m.get("type", "")).lower() == kind
    ]


def _confirm_errors(section: dict[str, Any]) -> list[str]:
    return [m for m in _confirm_messages(section, "error") if m]


def _confirm_warnings(section: dict[str, Any]) -> list[str]:
    return [m for m in _confirm_messages(section, "warning") if m]


def _is_login_path(url: str) -> bool:
    """True when a URL's PATH is one of Fidelity's logged-out destinations.

    Tests ``urlsplit(url).path`` and never the whole URL. The bounce carries the
    original destination in a query string
    (``?AuthRedUrl=https://digital.fidelity.com/ftgw/digital/portfolio/positions``),
    so a substring test against the full URL reports a logged-out redirect as a
    success. The cookie probe hit exactly that bug and reported a false PASS.
    """
    path = urlsplit(url or "").path.lower()
    return any(marker in path for marker in _LOGIN_PATH_MARKERS)


def _is_positions_path(url: str) -> bool:
    """True when a URL's PATH is the real, logged-in positions page."""
    if _is_login_path(url):
        return False
    return _POSITIONS_PAGE_PATH in urlsplit(url or "").path.lower()


# Public alias for the pure ``str -> bool`` authentication predicate. The
# path-only rule is the one regression this module cares most about, so it is
# reachable by name rather than only through a page object.
_is_authenticated_url = _is_positions_path


def _domain_applies(domain: str, host: str) -> bool:
    """Standard cookie-domain match: exact host, or a dot-prefixed parent."""
    d = (domain or "").lstrip(".").lower()
    if not d:
        return False
    return host == d or host.endswith("." + d)


def _mint_conf_num() -> str:
    """Eight uppercase alphanumerics, minted client-side.

    Fidelity's trade ticket generates ``confNum`` in the browser — no server call
    issues it (settled 2026-08-29: the strings ``confNum`` and ``confirmation``
    appear zero times in the captured preview traffic, and no placeOrder fires on
    preview). Because we own the value, one is minted per logical order and
    reused verbatim if that order is ever re-sent by a human. See
    ``FidelityClient.trade`` for why this module itself never re-sends.
    """
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON at mode 600, creating ``tokens/`` if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2))
    os.chmod(path, 0o600)


def _summarise_keys(payload: Any) -> str:
    """Top-level key names of a response body, for diagnostics.

    Key NAMES only — never values. Fidelity's order responses were not captured
    during the design spike (requests only), so the first live order should have
    its shape read off this line and folded into ``_order_outcome``.
    """
    if isinstance(payload, dict):
        return ",".join(sorted(payload.keys())[:12]) or "<empty dict>"
    if isinstance(payload, list):
        return f"<list len={len(payload)}>"
    return f"<{type(payload).__name__}>"


# ---------------------------------------------------------------------------
# FidelitySession — owns the state files and the escalation ladder
# ---------------------------------------------------------------------------


class FidelitySession:
    """Owns ``tokens/fidelity_cookies.pkl`` + ``tokens/fidelity_ctx.json``.

    The only component in this module that knows a browser exists, and it only
    reaches for one at L1 (headless re-harvest) and L2 (headed login, driven by
    the operator through ``fidelity_interactive_login``).
    """

    def __init__(
        self,
        cookies_path: Path | str = COOKIES_PATH,
        ctx_path: Path | str = CTX_PATH,
        context: Optional[dict[str, Any]] = None,
    ) -> None:
        self.cookies_path = Path(cookies_path)
        self.ctx_path = Path(ctx_path)
        # Serialises L1: concurrent holdings reads must not each open a browser.
        self._harvest_lock = asyncio.Lock()
        # In-memory context, when a caller already holds one (a session dict
        # seeded by `get_fidelity_session`, or the mapping an L1 harvest hands
        # back). When set it takes precedence over the files, which is what
        # lets the whole HTTP path run without disk I/O.
        self._cookies_override: Optional[dict[str, str]] = None
        self._ctx_override: Optional[dict[str, Any]] = None
        if context:
            self.install_context(context)

    @classmethod
    def from_session_dict(cls, session: dict[str, Any]) -> "FidelitySession":
        """Adapt a ``session_manager`` entry into a live session object.

        Accepts either shape: an entry holding a ready-made ``FidelitySession``
        under ``"session"``, or one carrying the context inline
        (``cookies`` / ``csrf_token`` / ``body_template`` / ``account_ids``).
        """
        existing = session.get("session")
        if isinstance(existing, cls):
            return existing
        state = cls()
        state.install_context(session)
        return state

    def install_context(self, context: dict[str, Any]) -> None:
        """Adopt cookies and/or a CSRF context from an in-memory mapping.

        Tolerates both key spellings in play: ``positions_body`` (the raw string
        this module caches) and ``body_template`` (a dict, which is what the
        page actually sent before it was serialised). Missing pieces leave the
        corresponding override untouched, so a harvest that only refreshes the
        token does not blank the cookies.
        """
        cookies = context.get("cookies")
        if isinstance(cookies, dict) and cookies:
            self._cookies_override = {str(k): str(v) for k, v in cookies.items()}

        token = context.get("csrf_token")
        body: Any = context.get("positions_body")
        if body is None:
            body = context.get("body_template")
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        if isinstance(token, str) and token and isinstance(body, str) and body:
            self._ctx_override = {
                "csrf_token": token,
                "positions_body": body,
                "harvested_at": context.get("harvested_at", time.time()),
            }

        account_ids = context.get("account_ids")
        if isinstance(account_ids, (list, tuple)) and account_ids:
            self._account_ids_override: Optional[list[str]] = [
                str(a) for a in account_ids
            ]

    def account_ids(self) -> list[str]:
        """Account numbers known without a positions read.

        The positions request body already names every account (its ``accts``
        key), so the cached context is itself an account list. Falls back to an
        explicit ``account_ids`` override when one was supplied.
        """
        explicit = getattr(self, "_account_ids_override", None)
        if explicit:
            return list(explicit)
        ctx = self.load_ctx()
        if ctx is None:
            return []
        try:
            body = json.loads(ctx["positions_body"])
        except Exception:
            return []
        if not isinstance(body, dict):
            return []
        accounts = body.get("accts")
        if isinstance(accounts, (list, tuple)):
            return [str(a) for a in accounts if a]
        return []

    # -- state files -------------------------------------------------------

    def load_cookies(self) -> dict[str, str]:
        """Flatten the pickled zendriver jar into a curl_cffi cookie dict.

        The jar is a list of ``zendriver.cdp.network.Cookie`` objects, read
        duck-typed so this does not hard-depend on that class (a dict-shaped jar
        also works). Cookies scoped to hosts other than ``digital.fidelity.com``
        are dropped, and expired ones are skipped. On a name collision the more
        specific domain wins, which is what a browser would send.
        """
        if self._cookies_override is not None:
            return dict(self._cookies_override)
        if not self.cookies_path.exists():
            return {}
        try:
            with self.cookies_path.open("rb") as fh:
                raw = pickle.load(fh)
        except Exception as exc:  # a corrupt jar is a dead jar
            broker_event(
                f"Fidelity cookie jar could not be read ({type(exc).__name__}); "
                "treating the session as logged out",
                level="warning",
                logger=logger,
            )
            return {}

        if not isinstance(raw, (list, tuple)):
            return {}

        now = time.time()
        # name -> (domain_specificity, value); longer domain == more specific.
        best: dict[str, tuple[int, str]] = {}
        for cookie in raw:
            if isinstance(cookie, dict):
                name = cookie.get("name")
                value = cookie.get("value")
                domain = cookie.get("domain") or ""
                expires = cookie.get("expires")
            else:
                name = getattr(cookie, "name", None)
                value = getattr(cookie, "value", None)
                domain = getattr(cookie, "domain", "") or ""
                expires = getattr(cookie, "expires", None)

            if not name or value is None:
                continue
            if not _domain_applies(domain, API_HOST):
                continue
            # -1 (and 0) mean "session cookie": no expiry, always keep.
            if isinstance(expires, (int, float)) and expires > 0 and expires < now:
                continue

            specificity = len(domain.lstrip("."))
            current = best.get(name)
            if current is None or specificity >= current[0]:
                best[name] = (specificity, str(value))

        return {name: value for name, (_, value) in best.items()}

    def save_ctx(self, csrf_token: str, positions_body: str) -> None:
        """Cache the harvested CSRF token and positions body at mode 600."""
        if self._ctx_override is not None:
            self._ctx_override = {
                "csrf_token": csrf_token,
                "positions_body": positions_body,
                "harvested_at": time.time(),
            }
        _write_private_json(
            self.ctx_path,
            {
                "csrf_token": csrf_token,
                # Stored verbatim so the replay is byte-identical. The body
                # cannot be minimised or synthesised: `{"accts": [...]}` alone
                # and `{}` both return 500, and the full 10-key shape is not
                # derivable from anything we can read — it only ever comes from
                # an L1 interception.
                "positions_body": positions_body,
                "harvested_at": time.time(),
            },
        )

    def save_trade_token(self, token: str) -> None:
        """Merge a trade-scoped CSRF token into the cached context.

        Fidelity issues a SEPARATE CSRF token per front-end app -- the cookie jar
        carries `portsum_.csrf`, `_ap126216-pwe.csrf`, `_tradecontainer.csrf` and
        `_brkg.<id>.equitytradeticket.csrf` simultaneously. The token harvested
        from the positions page authenticates the positions read and returns
        **403** on every `/trade-equity/` endpoint, which is why `placeOrder`
        failed live on 2026-08-29 with both a stale and a freshly re-harvested
        token. Verified: a token taken from a trade-ticket request returns 200
        from `getquote`, where all six other candidates returned 403.
        """
        ctx = self.load_ctx() or {}
        merged = dict(ctx)
        merged["trade_csrf_token"] = token
        merged["trade_token_harvested_at"] = time.time()
        if self._ctx_override is not None:
            self._ctx_override = merged
        _write_private_json(self.ctx_path, merged)

    def load_ctx(self) -> Optional[dict[str, Any]]:
        """Read the cached context, or ``None`` when it is missing/unusable."""
        if self._ctx_override is not None:
            return dict(self._ctx_override)
        if not self.ctx_path.exists():
            return None
        try:
            ctx = json.loads(self.ctx_path.read_text())
        except Exception as exc:
            broker_event(
                f"Fidelity context cache is unreadable ({type(exc).__name__}); "
                "will re-harvest",
                level="warning",
                logger=logger,
            )
            return None
        if not isinstance(ctx, dict):
            return None
        token = ctx.get("csrf_token")
        body = ctx.get("positions_body")
        if not isinstance(token, str) or not token:
            return None
        if not isinstance(body, str) or not body:
            return None
        return ctx

    # -- request plumbing --------------------------------------------------

    def headers(self, csrf_token: str, referer: str) -> dict[str, str]:
        """Headers for an authenticated XHR.

        Deliberately does NOT set ``user-agent`` or the ``sec-ch-ua`` family:
        ``impersonate="chrome"`` supplies a self-consistent set, and overriding
        one half of a fingerprint is what ``browser_utils`` warns about. Fidelity
        fronts an Akamai Bot Manager sensor, so the TLS fingerprint is
        load-bearing exactly as it is for SoFi — plain httpx is not a substitute.
        """
        return {
            "accept": "application/json",
            "accept-language": "en-US,en;q=0.9",
            "content-type": "application/json",
            "origin": ORIGIN,
            "referer": referer,
            "x-csrf-token": csrf_token,
        }

    async def is_authenticated(self) -> bool:
        """True when the cached jar still reaches a logged-in positions page.

        Pure HTTP — no browser, no CSRF token needed (the page itself is a plain
        GET). Used by ``validate()`` and as the L1 pre-check.
        """
        cookies = self.load_cookies()
        if not cookies:
            return False
        try:
            response = await asyncio.to_thread(
                curl_requests.get,
                POSITIONS_PAGE_URL,
                impersonate="chrome",
                cookies=cookies,
                headers={"accept": "text/html,application/xhtml+xml", "referer": ORIGIN},
                timeout=_HTTP_TIMEOUT,
                allow_redirects=True,
            )
        except Exception as exc:
            broker_event(
                f"Fidelity session check failed to reach the site "
                f"({type(exc).__name__})",
                level="warning",
                logger=logger,
            )
            return False
        final_url = str(getattr(response, "url", "") or "")
        return response.status_code == 200 and not _is_login_path(final_url)

    # -- L0 -> L1 -> L2 ----------------------------------------------------

    async def _positions_request(
        self, ctx: dict[str, Any]
    ) -> tuple[int, Any, str]:
        """One L0 positions POST. Returns ``(status, parsed_json_or_None, final_url)``.

        Never raises for an HTTP-level failure — the ladder above decides what a
        given status means. Only a transport failure raises, and it is converted
        to a synthetic status so the caller can escalate uniformly.
        """
        cookies = self.load_cookies()
        if not cookies:
            return 0, None, ""

        body = ctx["positions_body"]
        try:
            response = await asyncio.to_thread(
                curl_requests.post,
                POSITIONS_API_URL,
                impersonate="chrome",
                cookies=cookies,
                headers=self.headers(ctx["csrf_token"], POSITIONS_PAGE_URL),
                # Sent as raw bytes, not re-serialised from a dict, so the
                # replay is byte-identical to what the page sent.
                data=body.encode("utf-8"),
                timeout=_HTTP_TIMEOUT,
                allow_redirects=True,
            )
        except Exception as exc:
            broker_event(
                f"Fidelity positions request failed in transport "
                f"({type(exc).__name__})",
                level="warning",
                logger=logger,
            )
            return 0, None, ""

        final_url = str(getattr(response, "url", "") or "")
        payload: Any = None
        if response.status_code == 200:
            try:
                payload = response.json()
            except Exception:
                payload = None
        return response.status_code, payload, final_url

    @staticmethod
    def _should_escalate(status: int, final_url: str) -> bool:
        """Whether an L0 outcome warrants one headless re-harvest.

        The spec names ``403`` and a ``/prgw/`` bounce. ``401`` and ``419`` are
        the same auth-shaped condition under different labels. ``0`` is our
        synthetic transport-failure code — a re-harvest is a cheap way to
        distinguish "network blip" from "jar died". ``500`` is included because
        the one documented way to earn a 500 here is a body Fidelity does not
        accept, and a stale cached body template is exactly that; without this,
        a stale ctx file would deadlock the broker until someone deleted it by
        hand. Escalation runs at most once per call either way, and L1 places no
        orders and uses no credentials, so a wrong guess costs one page load.
        """
        if _is_login_path(final_url):
            return True
        return status in (0, 401, 403, 419, 500)

    async def positions_payload(self) -> dict[str, Any]:
        """Raw positions JSON, running the full L0 -> L1 -> retry -> L2 ladder."""
        ctx = self.load_ctx()

        if ctx is not None:
            status, payload, final_url = await self._positions_request(ctx)
            if status == 200 and isinstance(payload, dict):
                return payload
            if not self._should_escalate(status, final_url):
                raise FidelityError(
                    f"Fidelity positions read failed with HTTP {status} and no "
                    "recoverable auth signal; not escalating"
                )
            broker_event(
                f"Fidelity positions read returned HTTP {status}; re-harvesting "
                "the session token headlessly",
                level="warning",
                logger=logger,
            )
        else:
            broker_event(
                "No cached Fidelity session context; harvesting one headlessly",
                logger=logger,
            )

        harvested = await self.harvest()
        if not harvested:
            raise FidelityAuthRequired(_L2_MESSAGE)
        if isinstance(harvested, dict):
            # A harvest may hand its result back directly instead of only
            # persisting it; adopt it so the retry below uses the fresh token.
            self.install_context(harvested)

        ctx = self.load_ctx()
        if ctx is None:
            raise FidelityAuthRequired(
                _L2_MESSAGE + " (the re-harvest produced no usable context)"
            )

        # Exactly one retry. A second failure means the jar is dead, not stale.
        status, payload, final_url = await self._positions_request(ctx)
        if status == 200 and isinstance(payload, dict):
            return payload
        raise FidelityAuthRequired(
            _L2_MESSAGE + f" (positions still failing after re-harvest: HTTP {status})"
        )

    # -- L1: headless re-harvest ------------------------------------------

    async def harvest_trade_token(self, headless: bool = True) -> str:
        """Harvest a trade-scoped CSRF token from the equity ticket page.

        Typing a symbol fires an ``autosuggest`` request that carries the token.
        Nothing is clicked, no order control is touched, and no order is created:
        this only reads a header off an outgoing autocomplete lookup.
        """
        import zendriver.cdp.network as cdp_network

        from .browser_utils import (
            create_browser,
            fill_field,
            navigate_and_wait,
            stop_browser,
        )

        found: dict[str, str] = {}

        def _on_request(event: Any) -> None:
            request = getattr(event, "request", None)
            if request is None or "/trade-equity/" not in getattr(request, "url", ""):
                return
            headers = {k.lower(): v for k, v in (request.headers or {}).items()}
            token = headers.get("x-csrf-token")
            if token:
                found.setdefault("token", token)

        browser = await create_browser(headless=headless)
        try:
            await browser.cookies.load(str(self.cookies_path))
            page = await browser.get("about:blank")
            page.add_handler(cdp_network.RequestWillBeSent, _on_request)
            await navigate_and_wait(page, TRADE_PAGE_URL)
            await asyncio.sleep(8)
            element = await page.select("#eq-ticket-dest-symbol", timeout=10)
            await fill_field(element, "F")
            for _ in range(8):
                await asyncio.sleep(1)
                if found:
                    break
            # The jar is re-saved from the same session that minted the token,
            # because the token is only valid alongside these cookies.
            await browser.cookies.save(str(self.cookies_path))
        finally:
            await stop_browser(browser)

        token = found.get("token", "")
        if not token:
            raise FidelityAuthRequired(_L2_MESSAGE)
        self.save_trade_token(token)
        broker_event("\u2713 Fidelity trade token harvested", logger=logger)
        return token

    async def trade_token(self, headless: bool = True) -> str:
        """A trade-scoped CSRF token that is VALIDATED before any order is sent.

        Validation runs against ``getquote``, which needs the same token but is
        read-only. This ordering is deliberate and load-bearing: ``trade()`` must
        never retry a ``placeOrder``, so a bad token has to be discovered and
        replaced BEFORE the order goes out, never after.
        """
        ctx = self.load_ctx() or {}
        token = ctx.get("trade_csrf_token") or ""
        if token and await self._trade_token_works(token):
            return token
        return await self.harvest_trade_token(headless=headless)

    async def _trade_token_works(self, token: str) -> bool:
        """True when ``getquote`` accepts the token. Read-only; places nothing."""
        cookies = self.load_cookies()
        if not cookies:
            return False
        try:
            response = await asyncio.to_thread(
                curl_requests.post,
                GET_QUOTE_URL,
                impersonate="chrome",
                cookies=cookies,
                headers=self.headers(token, TRADE_PAGE_URL),
                json={"symbols": "F"},
                timeout=_HTTP_TIMEOUT,
            )
        except Exception:
            return False
        return int(getattr(response, "status_code", 0)) == 200

    async def harvest(self, headless: bool = True) -> Any:
        """Re-harvest the CSRF token, body template, and cookie jar (L1).

        Opens ONE page against the positions URL and intercepts the outgoing
        positions ``POST`` via ``cdp.network.RequestWillBeSent``. The token is
        minted client-side (it is neither a cookie nor present in the served
        HTML), so interception is the only way to obtain it.

        Uses no credentials, so it is safe to run unattended. Returns ``False``
        rather than raising when it cannot recover — the caller turns that into
        the L2 instruction.
        """
        async with self._harvest_lock:
            return await self._harvest_locked(headless)

    async def _harvest_locked(self, headless: bool) -> Any:
        if not self.load_cookies():
            broker_event(
                "No Fidelity cookies available; a headless harvest has nothing "
                "to work with",
                level="warning",
                logger=logger,
            )
            return False

        # Imported here, not at module scope, so the L0 hot path never pulls
        # zendriver in at all.
        import zendriver.cdp.network as cdp_network  # noqa: PLC0415

        from .browser_utils import (  # noqa: PLC0415
            create_browser,
            get_page_url,
            navigate_and_wait,
            poll_for_condition,
            stop_browser,
        )

        captured: dict[str, str] = {}

        def _on_request(event: Any) -> None:
            if captured:
                return
            request = getattr(event, "request", None)
            if request is None:  # RequestWillBeSentExtraInfo carries no .request
                return
            url = getattr(request, "url", "") or ""
            if POSITIONS_API_PATH not in url:
                return
            headers = {
                str(k).lower(): v for k, v in (getattr(request, "headers", None) or {}).items()
            }
            token = headers.get("x-csrf-token")
            body = getattr(request, "post_data", None)
            if token and body:
                captured["csrf_token"] = str(token)
                captured["positions_body"] = str(body)

        browser = None
        try:
            browser = await create_browser(headless=headless)
            try:
                await asyncio.wait_for(
                    browser.cookies.load(str(self.cookies_path)), timeout=15
                )
            except Exception as exc:
                broker_event(
                    f"Could not load the Fidelity cookie jar into the browser "
                    f"({type(exc).__name__})",
                    level="warning",
                    logger=logger,
                )
                return False

            page = await browser.get("about:blank")
            page.add_handler(cdp_network.RequestWillBeSent, _on_request)
            await navigate_and_wait(page, POSITIONS_PAGE_URL)

            async def _captured() -> bool:
                return bool(captured)

            await poll_for_condition(
                _captured, timeout=_HARVEST_TIMEOUT, interval=1
            )

            if not captured:
                landed = await get_page_url(page)
                if _is_login_path(landed):
                    broker_event(
                        "Fidelity bounced the headless session to its login page; "
                        "the cookie jar is no longer trusted",
                        level="warning",
                        logger=logger,
                    )
                else:
                    broker_event(
                        "Fidelity positions page loaded but never issued the "
                        "positions request; nothing to harvest",
                        level="warning",
                        logger=logger,
                    )
                return False

            self.save_ctx(captured["csrf_token"], captured["positions_body"])

            # Refresh the jar too: the page load rotates short-lived cookies.
            try:
                await asyncio.wait_for(
                    browser.cookies.save(str(self.cookies_path)), timeout=15
                )
                os.chmod(self.cookies_path, 0o600)
            except Exception as exc:  # non-fatal — the token is what we came for
                broker_event(
                    f"Harvested the Fidelity token but could not re-save the "
                    f"cookie jar ({type(exc).__name__})",
                    level="warning",
                    logger=logger,
                )

            broker_event("✓ Fidelity session context re-harvested", logger=logger)
            return True
        except Exception as exc:
            broker_event(
                f"Fidelity headless harvest failed: {type(exc).__name__}",
                level="error",
                logger=logger,
                exc=exc,
            )
            return False
        finally:
            await stop_browser(browser, log=logger)


# ---------------------------------------------------------------------------
# FidelityClient — pure HTTP, never constructs a browser
# ---------------------------------------------------------------------------


class FidelityClient:
    """Holdings, orders, and validation over ``curl_cffi``.

    Every method asks :class:`FidelitySession` for cookies, headers, and the
    positions body template. This class contains no browser code at all — the
    only escalation it can cause is the one ``FidelitySession`` performs on its
    behalf inside ``positions_payload``.
    """

    def __init__(self, session: FidelitySession) -> None:
        self.session = session

    # -- positions ---------------------------------------------------------

    @staticmethod
    def _row_data(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Locate ``rowData`` in the positions payload.

        Top level first (that is where it was observed), then one level of
        nesting, because the grid payload has been reshaped by Fidelity before
        and a wrapper key is the cheapest thing to survive.
        """
        rows = payload.get("rowData")
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
        for value in payload.values():
            if isinstance(value, dict) and isinstance(value.get("rowData"), list):
                return [r for r in value["rowData"] if isinstance(r, dict)]
        return []

    @staticmethod
    def _accounts_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Every distinct account in the payload, in first-seen order.

        Collected from ALL row types, not just POSITION rows: an account holding
        no equities still appears (as ACCOUNT / POSITION_CORE rows) and is still
        a valid buy target.
        """
        accounts: list[dict[str, str]] = []
        seen: set[str] = set()
        for row in rows:
            num = row.get("actNum")
            if not num or str(num) in seen:
                continue
            seen.add(str(num))
            accounts.append({"actNum": str(num), "actNam": str(row.get("actNam") or "")})
        return accounts

    async def get_holdings(self, ticker: Optional[str] = None) -> dict[str, list[dict[str, Any]]]:
        """Positions keyed by account number.

        Shape matches the other brokers: ``{account: [{symbol, quantity, price,
        cost_basis, current_value}, ...]}``. Only ``rowType == "POSITION"`` rows
        are kept — POSITION_CORE is the core cash/money-market sweep, and
        ACCOUNT / ACCOUNT_TOTAL / SPACER / GRAND_TOTAL are grid furniture.

        Raises rather than returning an empty result on failure; see the module
        docstring for why a falsy Fidelity holdings result is dangerous.
        """
        payload = await self.session.positions_payload()
        rows = self._row_data(payload)
        if not rows:
            raise FidelityError(
                "Fidelity positions payload contained no rowData "
                f"(top-level keys: {_summarise_keys(payload)})"
            )

        wanted = ticker.upper() if ticker else None
        holdings: dict[str, list[dict[str, Any]]] = {}
        kept = 0

        for row in rows:
            if str(row.get("rowType") or "").upper() != _POSITION_ROW_TYPE:
                continue
            symbol = _row_symbol(row)
            if not symbol:
                continue
            if wanted and symbol != wanted:
                continue

            account = str(row.get("actNum") or "").strip()
            if not account:
                continue

            quantity = _cell(row, "qty")
            price = _cell(row, "lstPrc", "lstPrStk")
            # Cost basis as the grid reports it, treated as a position total to
            # match `cost_basis` everywhere else in this codebase. Fidelity
            # exposes both a per-share and a total column, so the total is
            # preferred and the per-share one is only a fallback.
            cost_basis = _cell(row, "cstBasTot", "cstBasStk", "cstBasShr")
            current_value = _cell(row, "curVal")

            holdings.setdefault(account, []).append(
                {
                    "symbol": symbol,
                    "quantity": quantity,
                    "price": round(price, 2),
                    "cost_basis": round(cost_basis, 2) if cost_basis else None,
                    "current_value": round(current_value, 2),
                }
            )
            kept += 1

        # Account numbers are never logged — counts only.
        broker_event(
            f"Fidelity: {kept} position(s) across {len(holdings)} account(s)"
            + (f" for {wanted}" if wanted else ""),
            logger=logger,
        )
        return holdings

    async def list_accounts(self) -> list[dict[str, str]]:
        """Every account Fidelity exposes, as ``{"actNum", "actNam"}`` dicts."""
        payload = await self.session.positions_payload()
        return self._accounts_from_rows(self._row_data(payload))

    # -- quotes / validation ----------------------------------------------

    async def get_quote(self, ticker: str) -> Optional[dict[str, Any]]:
        """``POST /trade-equity/getquote``. ``None`` when the symbol is unknown."""
        cookies = self.session.load_cookies()
        if not cookies:
            return None
        try:
            trade_token = await self.session.trade_token()
        except FidelityError:
            return None
        try:
            response = await asyncio.to_thread(
                curl_requests.post,
                GET_QUOTE_URL,
                impersonate="chrome",
                cookies=cookies,
                headers=self.session.headers(trade_token, TRADE_PAGE_URL),
                json={"symbols": ticker.upper()},
                timeout=_HTTP_TIMEOUT,
                allow_redirects=True,
            )
        except Exception as exc:
            broker_event(
                f"Fidelity quote request failed ({type(exc).__name__})",
                level="warning",
                logger=logger,
            )
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    async def validate(self, ticker: Optional[str] = None) -> tuple[Optional[bool], str]:
        """Pre-flight check. ``(True, "")`` / ``(False, reason)`` / ``(None, "")``.

        With a ticker: confirm Fidelity quotes it. Without one: confirm the
        cached session still authenticates, which is the only meaningful
        zero-argument answer.
        """
        if not await self.session.is_authenticated():
            return (False, "Fidelity session expired; run ./stockshotgun fidelity-login")
        if not ticker:
            return (True, "")
        quote = await self.get_quote(ticker)
        if quote is None:
            return (False, f"{ticker.upper()} not quotable on Fidelity")
        return (True, "")

    # -- orders ------------------------------------------------------------

    @staticmethod
    def build_order_details(
        *,
        side: str,
        qty: float,
        ticker: str,
        price: Optional[float],
        acct_num: str,
        acct_name: str,
        conf_num: str,
    ) -> dict[str, Any]:
        """The 18-field ``orderDetails`` body, in the captured field order.

        ``orderActionCode`` mirrors ``orderAction`` — both carry ``B``/``S`` and
        Fidelity sets them together. A market order is ``priceTypeCode="M"`` with
        ``limitPrice`` null; a limit order sets ``priceTypeCode="L"`` and the
        price. ``previewInd``/``confInd`` are both ``true`` on the submitted
        call, which is what the live capture showed — preview is a client-side
        render, not a server-side order stage.
        """
        action = "B" if str(side).lower() == "buy" else "S"
        is_limit = price is not None
        return {
            "orderAction": action,
            "orderActionCode": action,
            "priceTypeCode": "L" if is_limit else "M",
            "qty": normalize_qty(qty),
            "limitPrice": round(float(price), 2) if price is not None else None,
            "tifCode": "D",
            "acctNum": acct_num,
            "acctName": acct_name,
            "qtyTypeCode": "S",
            "symbol": ticker.upper(),
            "stopPrice": None,
            "condition": "N",
            "acctTypeCode": None,
            "isTradeTypeAvailable": False,
            "previewInd": True,
            "confInd": True,
            "routeCode": None,
            "confNum": conf_num,
        }

    @staticmethod
    def _order_outcome(status: int, payload: Any) -> tuple[Optional[bool], str]:
        """Interpret a placeOrder response. ``True`` ok, ``False`` failed, ``None`` unknown.

        The design capture recorded requests only, never responses, so the
        success shape here is inferred rather than observed. It is deliberately
        conservative: a confirmation-shaped key is a definite yes, an
        error-shaped key is a definite no, and anything else on a 200 is
        accepted as success with the response's key names logged so the first
        live order can tighten this.
        """
        if status != 200:
            return (False, f"HTTP {status}")
        if not isinstance(payload, dict):
            return (None, f"unparseable response body ({_summarise_keys(payload)})")

        # OBSERVED contract (2026-08-29, real response body at last). Fidelity
        # answers HTTP 200 for a REJECTED order and puts the verdict in the body:
        #   {"place": {"orderConfirmDetail": {"respTypeCode": "E", ...},
        #              "orderConfirmMsgs": {"orderConfirmMessage": [
        #                  {"type": "error", "code": "2999",
        #                   "detail": "Code=000972,Text=We are unable to process
        #                              your order at this time..."}]}}}
        # `respTypeCode` "E" is the authoritative rejection flag. Reading a 200 as
        # success is what let nine rejected sells be reported as placed.
        place = payload.get("place")
        if isinstance(place, dict):
            detail = place.get("orderConfirmDetail")
            resp_type = (detail or {}).get("respTypeCode") if isinstance(detail, dict) else None
            messages = (
                ((place.get("orderConfirmMsgs") or {}).get("orderConfirmMessage") or [])
                if isinstance(place.get("orderConfirmMsgs"), dict)
                else []
            )
            errors = [
                str(m.get("detail") or m.get("message") or "")
                for m in messages
                if isinstance(m, dict) and str(m.get("type", "")).lower() == "error"
            ]
            if str(resp_type).upper() == "E" or errors:
                return (False, "; ".join(e for e in errors if e) or "Fidelity rejected the order")
            if resp_type is not None:
                return (True, "")
            # A `place` body with no verdict field is not a success we can assert.
            return (None, f"placeOrder returned a `place` body with no respTypeCode "
                          f"({_summarise_keys(place)})")

        for key in ("confNum", "confirmationNumber", "orderNum", "orderNumber", "orderId"):
            if payload.get(key):
                return (True, "")

        for key in ("error", "errors", "errorMessage", "errorMessages", "faults"):
            value = payload.get(key)
            if value:
                return (False, f"Fidelity reported {key}")
        if payload.get("success") is False:
            return (False, "Fidelity reported success=false")

        # FAIL CLOSED. This used to `return (True, "")` for any 200 whose body
        # matched no known shape, on the theory that a 200 meant the order took.
        # It does not. On 2026-08-29 nine sells returned HTTP 200 with a body
        # keyed `place`, this branch reported every one of them as placed, and
        # Fidelity's own activity page showed that NONE of them existed.
        # An unrecognised body is now UNKNOWN, which makes `trade()` raise
        # FidelityOrderAmbiguous instead of claiming a fill it cannot see.
        return (
            None,
            "placeOrder returned HTTP 200 but an unrecognised body "
            f"({_summarise_keys(payload)}); cannot confirm the order was accepted",
        )

    async def get_order_status(
        self, account_num: str, order_id: str
    ) -> dict[str, Any]:
        """Look one order up by its Fidelity confirmation number.

        Returns a normalised dict. ``found`` is False when Fidelity reports
        ``isNotFound``; ``status`` is its own wording (``Open``, ``Executed``,
        ``Cancelled``) and ``decode_status`` the machine form.

        **A confirmation number that does not exist returns HTTP 500, not
        ``isNotFound``** (verified live 2026-08-29 with a junk id). So a raised
        ``FidelityError`` here does NOT prove the order is absent -- it is
        indistinguishable from a server hiccup. Callers must not read it as "the
        order was never placed"; the post-place check in ``_place_one``
        deliberately keeps a placed order marked placed-but-unconfirmed when this
        raises, because claiming "not placed" is exactly the false certainty that
        made nine phantom successes possible in the first place.
        """
        cookies = self.session.load_cookies()
        if not cookies:
            raise FidelityError("no Fidelity cookie jar")
        trade_token = await self.session.trade_token()
        cookies = self.session.load_cookies()

        response = await asyncio.to_thread(
            curl_requests.post,
            ORDER_STATUS_URL,
            impersonate="chrome",
            cookies=cookies,
            headers=self.session.headers(trade_token, TRADE_PAGE_URL),
            json={"accountNum": account_num, "orderId": order_id},
            timeout=_HTTP_TIMEOUT,
        )
        status_code = int(getattr(response, "status_code", 0))
        if status_code != 200:
            raise FidelityError(f"orderStatus HTTP {status_code}")
        payload = response.json()

        order_a = payload.get("orderA") or {}
        if order_a.get("isNotFound"):
            return {"found": False, "conf_num": order_id, "account": account_num}

        details = (
            ((order_a.get("details") or {}).get("order") or {})
            .get("orderDetails", {})
            .get("orderDetail")
        )
        first = details[0] if isinstance(details, list) and details else {}
        status_detail = first.get("statusDetail") or {}
        amount = status_detail.get("amountDetail") or {}
        base = first.get("baseOrderDetail") or {}
        ids = first.get("idDetail") or {}

        return {
            "found": True,
            "account": first.get("acctNum") or account_num,
            "conf_num": ids.get("confNum") or order_id,
            "system_order_id": ids.get("systemOrderId"),
            "status": status_detail.get("statusDesc"),
            "decode_status": status_detail.get("decodeStatus"),
            "cancelable": status_detail.get("cancelableInd"),
            "side": base.get("orderActionCode"),
            "qty": _num(base.get("qty")),
            "qty_executed": _num(amount.get("qtyExec")),
            "qty_remaining": _num(amount.get("qtyRemaining")),
            "description": base.get("description"),
        }

    async def _preview_one(
        self, order_details: dict[str, Any]
    ) -> tuple[Optional[str], str]:
        """Run the PREVIEW stage and return the confirmation number it issues.

        This is the step the module was missing entirely. Fidelity's `confNum` is
        server-issued: `previewSrvc` answers with
        ``preview.orderConfirmDetail.confNum`` (format ``2C10xxxx``) alongside
        real pricing, and `placeOrder` rejects any other value -- nine sells with
        client-minted numbers were refused with code 000972/098765 while
        reporting HTTP 200.

        Preview is non-committal, so unlike `placeOrder` this call is safe to
        repeat. ``respTypeCode`` ``"V"`` means the preview validated; ``"E"`` is a
        rejection. Warnings (``type: "warning"``) are NOT failures: a market order
        placed out of hours previews with code 000915 saying it will trade at the
        next open, which is exactly the intended behaviour.
        """
        cookies = self.session.load_cookies()
        if not cookies:
            return (None, "no Fidelity cookie jar")
        try:
            trade_token = await self.session.trade_token()
        except FidelityError as exc:
            return (None, f"could not obtain a Fidelity trade token: {exc}")
        cookies = self.session.load_cookies()

        body = dict(order_details)
        body["confInd"] = False
        body.pop("confNum", None)

        try:
            response = await asyncio.to_thread(
                curl_requests.post,
                PREVIEW_ORDER_URL,
                impersonate="chrome",
                cookies=cookies,
                headers=self.session.headers(trade_token, TRADE_PAGE_URL),
                json={"orderDetails": body},
                timeout=_HTTP_TIMEOUT,
            )
        except Exception as exc:
            return (None, f"preview did not return ({type(exc).__name__})")

        status = int(getattr(response, "status_code", 0))
        if status != 200:
            return (None, f"preview HTTP {status}")
        try:
            payload = response.json()
        except Exception:
            return (None, "preview returned an unparseable body")

        preview = payload.get("preview")
        if not isinstance(preview, dict):
            return (None, f"preview body had no `preview` key ({_summarise_keys(payload)})")

        detail = preview.get("orderConfirmDetail")
        if not isinstance(detail, dict):
            errors = _confirm_errors(preview)
            return (None, "; ".join(errors) or "preview returned no orderConfirmDetail")

        if str(detail.get("respTypeCode", "")).upper() == "E":
            errors = _confirm_errors(preview)
            return (None, "; ".join(errors) or "Fidelity rejected the preview")

        conf_num = detail.get("confNum")
        if not conf_num:
            return (None, "preview validated but issued no confNum")

        for warning in _confirm_warnings(preview):
            broker_event(f"Fidelity preview warning: {warning}", level="warning", logger=logger)
        return (str(conf_num), "")

    async def _place_one(
        self, order_details: dict[str, Any]
    ) -> tuple[Optional[bool], str, str]:
        """Send exactly ONE placeOrder. Never retries. See ``trade``."""
        ctx = self.session.load_ctx()
        if ctx is None:
            return (False, "no cached Fidelity session context", "")
        cookies = self.session.load_cookies()
        if not cookies:
            return (False, "no Fidelity cookie jar", "")

        # PREVIEW FIRST. `confNum` is server-issued; a minted one is refused.
        # Preview is non-committal and therefore safe to run here, and it also
        # surfaces pricing and out-of-hours warnings before anything is placed.
        conf_num, preview_reason = await self._preview_one(order_details)
        if not conf_num:
            return (False, f"preview failed, order not sent: {preview_reason}", "")
        order_details = dict(order_details)
        order_details["confNum"] = conf_num
        order_details["confInd"] = True

        # Resolve and VALIDATE the trade-scoped token before the order goes out.
        # `ctx["csrf_token"]` is the positions token and 403s on every
        # /trade-equity/ endpoint. Doing this here, ahead of the POST, is what
        # lets `trade()` keep its never-retry rule: a bad token becomes a clean
        # pre-flight failure instead of an ambiguous half-sent order.
        try:
            trade_token = await self.session.trade_token()
        except FidelityError as exc:
            return (False, f"could not obtain a Fidelity trade token: {exc}", conf_num)
        # Re-read: harvesting rewrites the jar from the minting session.
        cookies = self.session.load_cookies()

        try:
            response = await asyncio.to_thread(
                curl_requests.post,
                PLACE_ORDER_URL,
                impersonate="chrome",
                cookies=cookies,
                headers=self.session.headers(trade_token, TRADE_PAGE_URL),
                json={"orderDetails": order_details},
                timeout=_HTTP_TIMEOUT,
                allow_redirects=True,
            )
        except Exception as exc:
            # A timeout or a reset is NOT evidence the order missed Fidelity.
            # Report it as unknown so the caller raises rather than claiming
            # "not placed".
            return (
                None,
                f"placeOrder did not return ({type(exc).__name__}) — the order may "
                "have reached Fidelity",
                conf_num,
            )

        payload: Any = None
        try:
            payload = response.json()
        except Exception:
            payload = None

        broker_event(
            f"Fidelity placeOrder -> HTTP {response.status_code}, response keys: "
            f"{_summarise_keys(payload)}",
            logger=logger,
        )
        _ok, _reason = self._order_outcome(response.status_code, payload)
        # CONFIRM AGAINST FIDELITY, not against our own parse of its reply.
        # Today's lesson: nine sells were reported placed on the strength of an
        # HTTP 200 and none existed. A success claim now has to survive asking
        # Fidelity whether the order is really there.
        if _ok is True and conf_num:
            acct = str(order_details.get("acctNum") or "")
            try:
                status = await self.get_order_status(acct, conf_num)
            except Exception as exc:  # a read failure is not an order failure
                broker_event(
                    f"Fidelity order {conf_num} placed but its status read failed "
                    f"({type(exc).__name__}); treating as placed, unconfirmed",
                    level="warning",
                    logger=logger,
                )
                return (_ok, _reason, conf_num)
            if not status.get("found"):
                # Do NOT downgrade to False: the order may simply not have
                # propagated yet, and "not placed" is a claim we cannot make.
                return (
                    None,
                    f"placeOrder reported success but orderStatus cannot find "
                    f"{conf_num} yet; verify before re-sending",
                    conf_num,
                )
            broker_event(
                f"Fidelity order {conf_num} confirmed: {status.get('status')}",
                logger=logger,
            )
        return (_ok, _reason, conf_num)

    async def _resolve_target_accounts(
        self, side: str, symbol: str
    ) -> list[dict[str, str]]:
        """The accounts this order fans out to, in first-seen order.

        A ``buy`` targets every discovered account — the RSA pattern is one
        share per account. A ``sell`` targets only accounts that actually hold
        the symbol, because selling into an account with no position is a
        rejection at best.

        Note this is Fidelity's one asymmetry: the positions READ carries every
        account in a single body, but an ORDER carries exactly one ``acctNum``.
        That is why the fan-out lives here rather than in the registry — the
        trade fn is account-blind (``multi_account=False`` /
        ``account_scoped_trade=False``, per the spec), so the engine sends one
        leg and this function expands it. Migrating both registry flags together
        is the documented end state.
        """
        rows: list[dict[str, Any]] = []
        try:
            rows = self._row_data(await self.session.positions_payload())
        except FidelityAuthRequired:
            raise
        except FidelityError as exc:
            broker_event(
                f"Fidelity account discovery failed ({exc}); falling back to the "
                "cached account list",
                level="warning",
                logger=logger,
            )

        accounts = self._accounts_from_rows(rows)
        if not accounts:
            # No live grid to read: fall back to the account numbers carried in
            # the cached positions body. Names are unknown there, which Fidelity
            # tolerates — `acctNum` is what identifies the account.
            accounts = [
                {"actNum": num, "actNam": ""} for num in self.session.account_ids()
            ]
        if not accounts:
            broker_event(
                "No Fidelity accounts discovered; nothing to trade",
                level="warning",
                logger=logger,
            )
            return []

        if side != "sell":
            return accounts

        if not rows:
            broker_event(
                f"Fidelity returned no position rows, so this {symbol} sell could "
                "not be matched to a holding account; using the cached account "
                "list. Fidelity rejects a sell against an account with no shares.",
                level="warning",
                logger=logger,
            )
            return accounts

        holders = {
            str(row.get("actNum"))
            for row in rows
            if str(row.get("rowType") or "").upper() == _POSITION_ROW_TYPE
            and _row_symbol(row) == symbol  # sym is a dict; see _row_symbol
            and _cell(row, "qty") > 0
        }
        candidates = [a for a in accounts if a["actNum"] in holders]
        if not candidates:
            broker_event(
                f"No Fidelity account holds {symbol}; nothing to sell",
                level="warning",
                logger=logger,
            )
        return candidates

    async def trade(
        self, side: str, qty: float, ticker: str, price: Optional[float] = None
    ) -> bool:
        """Place exactly ONE Fidelity order. True when it confirmed.

        **This function never retries a placeOrder, and never issues more than
        one, by design.** Fidelity's deduplication behaviour on ``confNum`` is
        unknown, and a timeout is not evidence the order failed to arrive. A
        retry could therefore place a second live order — and because the
        post-split sweep treats an unsold position as work to redo, a silent
        duplicate sell is the worst failure available in this system.

        The one-order rule is also an enforcement-accounting rule. Fidelity is
        registered ``multi_account=False`` / ``account_scoped_trade=False``
        (spec, Registry entry), so the engine mints ONE leg token and records
        ONE leg outcome per call. Placing an order in every account under that
        single leg would put N live orders behind one unit of accounting — a
        smaller version of the N² hazard the registry's own comments call out,
        and one approval silently becoming N sells. Candidate accounts beyond
        the first are reported loudly instead. Real per-account fan-out is the
        documented end state and arrives when both registry flags migrate
        together.

        The escalation ladder runs *before* any order, never after: the account
        discovery read exercises L0 -> L1 -> retry, so by the time we POST
        placeOrder the CSRF token and cookie jar are known good. Nothing after a
        POST can trigger an escalation, a re-harvest, or a resend.

        One ``confNum`` is minted per leg and used exactly once. If a leg comes
        back ambiguous, :class:`FidelityOrderAmbiguous` is raised carrying that
        ``confNum`` so a human can reconcile against it — the value is ours, so
        it is the audit handle whether or not Fidelity dedupes on it. Reuse it
        verbatim if that same logical order is ever deliberately re-sent.
        """
        side_l = str(side).lower()
        if side_l not in ("buy", "sell"):
            raise FidelityError(f"Unsupported Fidelity order side: {side!r}")

        symbol = ticker.upper()
        accounts = await self._resolve_target_accounts(side_l, symbol)
        if not accounts:
            return False

        if len(accounts) > 1:
            # Loud, because the shortfall is otherwise invisible: a sweep that
            # sold one of three accounts looks like a clean success and leaves
            # shares behind. One approved call is one live order (see the
            # docstring); reaching the rest takes another approval.
            broker_event(
                f"Fidelity has {len(accounts)} candidate account(s) for this "
                f"{side_l} of {symbol}; placing ONE order, on account 1. Re-run "
                "to reach the others, and re-check holdings before treating the "
                "position as closed.",
                level="warning",
                logger=logger,
            )
        accounts = accounts[:1]

        placed = 0
        failed = 0
        ambiguous: list[str] = []

        for index, account in enumerate(accounts, start=1):
            order_details = self.build_order_details(
                side=side_l,
                qty=qty,
                ticker=symbol,
                price=price,
                acct_num=account["actNum"],
                acct_name=account["actNam"],
                conf_num="",  # issued by previewSrvc inside _place_one
            )
            # Account numbers are never logged — a positional index and the
            # confNum are enough to reconcile, and neither is a secret.
            broker_event(
                f"Fidelity: {side_l} {normalize_qty(qty)} {symbol} "
                f"({'limit ' + str(price) if price is not None else 'market'}) "
                f"on account {index}/{len(accounts)}",
                logger=logger,
            )

            ok, reason, conf_num = await self._place_one(order_details)

            if ok is True:
                placed += 1
                broker_event(
                    f"✓ Fidelity {side_l} placed on account {index}/{len(accounts)} "
                    f"(confNum {conf_num})",
                    logger=logger,
                )
            elif ok is False:
                failed += 1
                broker_event(
                    f"Fidelity order failed on account {index}/{len(accounts)} "
                    f"(confNum {conf_num}): {reason}",
                    level="warning",
                    logger=logger,
                )
            else:
                ambiguous.append(f"account {index}/{len(accounts)} confNum {conf_num}")
                broker_event(
                    f"Fidelity order AMBIGUOUS on account {index}/{len(accounts)} "
                    f"(confNum {conf_num}): {reason}",
                    level="error",
                    logger=logger,
                )

        if ambiguous:
            # Raised, not returned as False: False is recorded upstream as "the
            # order was not placed", which is a claim we cannot make. The whole
            # tally goes in the message so a partially-successful fan-out is not
            # lost behind the raise.
            raise FidelityOrderAmbiguous(
                f"Fidelity {side_l} of {normalize_qty(qty)} {symbol}: "
                f"{placed} confirmed, {failed} failed, {len(ambiguous)} AMBIGUOUS "
                f"({'; '.join(ambiguous)}). DO NOT re-run this order. Check "
                "Fidelity's order history for these confirmation numbers and "
                "reconcile by hand."
            )

        return placed > 0


# ---------------------------------------------------------------------------
# module-level wrappers — the registry's expected symbol shape
# ---------------------------------------------------------------------------


def _client_from(session: dict[str, Any]) -> FidelityClient:
    """Build a client from a ``session_manager`` entry, whatever shape it has."""
    return FidelityClient(FidelitySession.from_session_dict(session))


async def fidelityGetHoldings(ticker: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Get holdings from all Fidelity accounts.

    Returns ``None`` only when Fidelity is not configured at all. Every other
    failure RAISES — see the module docstring: the execution engine surfaces a
    raising holdings fn as an explicit error, while ``None`` degrades into an
    empty per-account map that the post-split sweep would read as "the shares
    are gone".
    """
    await rate_limiter.wait_if_needed(BROKER_NAME)

    from .session_manager import session_manager

    session = await session_manager.get_session(BROKER_NAME)
    if not session:
        broker_event(
            "No Fidelity credentials supplied, skipping",
            level="warning",
            logger=logger,
        )
        return None

    return await _client_from(session).get_holdings(ticker)


async def fidelityTrade(
    side: str, qty: float, ticker: str, price: Optional[float] = None
) -> Optional[bool]:
    """Execute a trade on Fidelity.

    Returns:
        True: at least one account leg confirmed
        False: every leg failed definitively (no order reached Fidelity)
        None: no credentials (broker skipped)

    Raises :class:`FidelityOrderAmbiguous` when a leg's outcome is unknown, and
    :class:`FidelityAuthRequired` when the session is dead. Both surface upstream
    as ``broker_sdk_failure`` with the message as the leg detail, which is the
    honest answer — unlike ``False``, which is recorded as "the order was not
    placed".
    """
    await rate_limiter.wait_if_needed(BROKER_NAME)

    from .session_manager import session_manager

    session = await session_manager.get_session(BROKER_NAME)
    if not session:
        broker_event(
            "No Fidelity credentials supplied, skipping",
            level="warning",
            logger=logger,
        )
        return None

    return await _client_from(session).trade(side, qty, ticker, price)


async def fidelityValidate(
    side: Optional[str] = None,
    qty: Optional[float] = None,
    ticker: Optional[str] = None,
    price: Optional[float] = None,
) -> tuple[Optional[bool], str]:
    """Pre-flight validation for a Fidelity order.

    Every argument is optional so this satisfies both call shapes in play: the
    registry's ``validate_fn(action, qty, ticker, price)`` contract that
    ``ExecutionEngine.validate_targets`` uses, and a bare ``fidelityValidate()``
    session-health check.

    Returns:
        (True, ""): session is live and (if given) the ticker is quotable
        (False, reason): validation failed — the broker is skipped for the order
        (None, ""): no credentials
    """
    await rate_limiter.wait_if_needed(BROKER_NAME)

    from .session_manager import session_manager

    session = await session_manager.get_session(BROKER_NAME)
    if not session:
        return (None, "")

    try:
        return await _client_from(session).validate(ticker)
    except FidelityError as exc:
        return (False, str(exc).split("\n")[0][:100])
    except Exception as exc:
        return (False, f"{type(exc).__name__}: {exc}".split("\n")[0][:100])


async def fidelityGetOrderStatus(account_num: str, order_id: str) -> Optional[dict[str, Any]]:
    """Status of ONE Fidelity order by confirmation number.

    ``None`` only when Fidelity is not configured. Use this to check whether a
    sell is already working before placing another: the post-split sweep reads an
    unsold position as work to redo, so an in-flight order it cannot see is how a
    double-sell happens.
    """
    await rate_limiter.wait_if_needed(BROKER_NAME)
    from .session_manager import session_manager

    session = await session_manager.get_session(BROKER_NAME)
    if not session:
        broker_event("No Fidelity credentials supplied, skipping", level="warning", logger=logger)
        return None
    return await _client_from(session).get_order_status(account_num, order_id)


async def get_fidelity_session(session_manager: Any) -> Optional[dict[str, Any]]:
    """Get or create the Fidelity session.

    ``FIDELITY_USER``/``FIDELITY_PASS`` gate whether Fidelity is configured at
    all; they are NOT used to log in. Login is interactive and human-driven
    (``./stockshotgun fidelity-login``) because Fidelity challenges it with MFA.
    The runtime state that matters is the cookie jar and the cached context,
    both owned by :class:`FidelitySession`.
    """
    if "fidelity" not in session_manager._initialized:
        fidelity_user = os.getenv("FIDELITY_USER")
        fidelity_pass = os.getenv("FIDELITY_PASS")

        # The COOKIE JAR is the real credential here. `FIDELITY_USER`/`_PASS` are
        # never used to log in -- login is interactive and human-driven -- so
        # gating solely on them forced two meaningless placeholder secrets into
        # `.env` just to flip a boolean, and any process without them (the MCP
        # router, for one) silently reported Fidelity as unconfigured while a
        # perfectly good session sat on disk. An existing jar is sufficient.
        has_jar = COOKIES_PATH.exists()

        if not has_jar and not (fidelity_user and fidelity_pass):
            session_manager.sessions["fidelity"] = None
            session_manager._initialized.add("fidelity")
            return None

        try:
            os.makedirs("./tokens/", exist_ok=True)
            state = FidelitySession()
            session_manager.sessions["fidelity"] = {
                "username": fidelity_user or "",
                "password": fidelity_pass or "",
                "session": state,
                "cookies_path": str(state.cookies_path),
                "ctx_path": str(state.ctx_path),
            }
            if state.cookies_path.exists():
                broker_event("✓ Fidelity credentials loaded", logger=logger)
            else:
                broker_event(
                    "✓ Fidelity credentials loaded — no cookie jar yet; run "
                    "`./stockshotgun fidelity-login` before trading",
                    level="warning",
                    logger=logger,
                )
        except Exception as exc:
            broker_event(
                f"✗ Failed to initialize Fidelity session: {exc}",
                level="error",
                logger=logger,
                exc=exc,
            )
            session_manager.sessions["fidelity"] = None

        session_manager._initialized.add("fidelity")

    return session_manager.sessions.get("fidelity")


# ---------------------------------------------------------------------------
# interactive login (L2) — headed, human-driven, called by the CLI
# ---------------------------------------------------------------------------


async def fidelity_interactive_login(headless: bool = False) -> bool:
    """One-time headed login: a human logs in, then we save the jar and context.

    This is the ONLY place credentials are entered, and the human enters them —
    Fidelity issues an MFA challenge that nothing headless can answer. The
    ``headless`` parameter exists for tests and for the rare case of an operator
    driving a remote display; leaving it ``False`` is the supported path.

    On this host the caller needs ``DISPLAY`` and the session's ``XAUTHORITY``
    (``/run/user/<uid>/xauth_*``, randomised per session — discover it, never
    hardcode it).

    Returns True when the jar and the session context were both saved.
    """
    from .browser_utils import (  # noqa: PLC0415
        create_browser,
        get_page_url,
        navigate_and_wait,
        poll_for_condition,
        stop_browser,
    )

    state = FidelitySession()
    state.cookies_path.parent.mkdir(parents=True, exist_ok=True)

    browser = None
    try:
        browser = await create_browser(headless=headless)
        page = await browser.get(LOGIN_URL)
        broker_event(f"Browser open at {LOGIN_URL}", logger=logger)
        broker_event(
            f"Log in yourself, MFA included. Waiting up to {_LOGIN_TIMEOUT}s for "
            "the positions page.",
            logger=logger,
        )

        async def landed() -> bool:
            url = await get_page_url(page)
            if _is_positions_path(url):
                return True
            # Once credentials are in, nudge towards positions; a logged-in
            # session that idles on the dashboard would otherwise never land.
            if not _is_login_path(url):
                await navigate_and_wait(page, POSITIONS_PAGE_URL)
            return _is_positions_path(await get_page_url(page))

        if not await poll_for_condition(landed, timeout=_LOGIN_TIMEOUT, interval=3):
            broker_event(
                "Fidelity login never reached the positions page; nothing saved",
                level="error",
                logger=logger,
            )
            return False

        try:
            await asyncio.wait_for(
                browser.cookies.save(str(state.cookies_path)), timeout=15
            )
            os.chmod(state.cookies_path, 0o600)
        except Exception as exc:
            broker_event(
                f"Fidelity login succeeded but the cookie jar could not be saved: "
                f"{type(exc).__name__}",
                level="error",
                logger=logger,
                exc=exc,
            )
            return False

        broker_event(
            f"✓ Fidelity authenticated; cookie jar saved to {state.cookies_path} "
            "(mode 600)",
            logger=logger,
        )
    finally:
        await stop_browser(browser, log=logger)

    # Harvest the CSRF token and body template in a fresh page so the very
    # first L0 call has a warm cache. Headless here regardless of the login
    # mode: no credentials are involved and the jar is now known good.
    if not await state.harvest(headless=True):
        broker_event(
            "Cookie jar saved, but the session token could not be harvested. "
            "The first holdings read will retry the harvest itself.",
            level="warning",
            logger=logger,
        )
        return False

    broker_event("✓ Fidelity session context cached; ready for HTTP-only use", logger=logger)
    return True
