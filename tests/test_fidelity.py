"""Fidelity broker unit tests — no network, no browser, ever.

Everything here is driven against the contract in
``specs/fidelity-broker-integration.md`` (Accepted 2026-08-29). ``curl_requests``
is replaced with a recorder and ``browser_utils.create_browser`` with a tripwire,
so a test that reaches for either is visible rather than hanging on a login page.
State lives in a ``tmp_path`` cookie jar and context file; ``tokens/`` is never
touched.

The five things worth guarding, all of them either bugs that already happened or
expensive the first time:

1. Authentication is a question about ``urlsplit(url).path``, never the whole
   URL. Fidelity's logged-out bounce carries the original destination inside
   ``?AuthRedUrl=``, so a substring test on the full URL reads a redirect to the
   *login* page as a successful landing on positions. That produced a false
   ``PASS`` during the live cookie probe.
2. The escalation ladder. L0 must not touch a browser on the happy path, a
   ``403`` must buy exactly one L1 re-harvest and exactly one retry, and an L1
   failure must raise naming ``fidelity-login`` instead of returning empty
   holdings — the post-split sweep reads absence of shares as a state to act on.
3. ``placeOrder`` body construction: ``orderActionCode`` mirrors ``orderAction``,
   a market order leaves ``limitPrice`` null, a limit order sets both it and
   ``priceTypeCode``.
4. ``confNum`` discipline. It is minted client-side, and ``trade()`` must never
   automatically issue a second ``placeOrder``. A timeout is not evidence the
   order failed to reach Fidelity, and a silent duplicate sell is the worst
   failure available in this system.
5. Holdings parsing keeps only ``POSITION`` rows out of a ``rowData`` blob that
   also carries account, total, spacer and core-position rows.
"""

from __future__ import annotations

import asyncio
import json
import pickle
import time
from typing import Any, Callable

import pytest

from brokers import browser_utils
from brokers import fidelity
from brokers import registry


# --- URLs, verbatim from the spec's Evidence section ------------------------

# The exact bounce observed live on 2026-08-29. The destination survives in the
# query string, which is what makes a whole-URL substring test wrong.
BOUNCE_URL = (
    "https://digital.fidelity.com/prgw/digital/signin/retail"
    "?AuthRedUrl=https://digital.fidelity.com/ftgw/digital/portfolio/positions"
)
POSITIONS_PAGE_URL = "https://digital.fidelity.com/ftgw/digital/portfolio/positions"


# --- Fake HTTP layer --------------------------------------------------------


class FakeResponse:
    """Stands in for a ``curl_cffi`` response."""

    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        url: str = POSITIONS_PAGE_URL,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload if payload is not None else {})
        self.content = self.text.encode()
        self.url = url
        self.headers = {"content-type": "application/json"}

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


def _looks_like_preview(result: Any) -> bool:
    """True when a handler deliberately answered the preview call itself."""
    payload = getattr(result, "_payload", None)
    if payload is None:
        payload = getattr(result, "payload", None)
    return isinstance(payload, dict) and "preview" in payload


class RecordingHttp:
    """Replaces ``brokers.fidelity.curl_requests``.

    Records every request and delegates the response to ``handler``. Calls are
    made through ``asyncio.to_thread``, so these stay ordinary sync methods.
    """

    def __init__(self, handler: Callable[[str, str, dict], Any]) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self._handler = handler

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(("GET", url, kwargs))
        return self._handler("GET", url, kwargs)

    # A valid preview, as `previewSrvc` really answers. `confNum` is SERVER
    # issued -- the client never invents one -- so every order path must preview
    # first. Tests that care about preview override it via their own handler;
    # the rest get this so they can stay focused on placement.
    PREVIEW_OK = {
        "preview": {
            "acctNum": "X1",
            "orderConfirmDetail": {"respTypeCode": "V", "confNum": "2C10TEST"},
        }
    }

    def post(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(("POST", url, kwargs))
        result = self._handler("POST", url, kwargs)
        if "previewSrvc" in url and not _looks_like_preview(result):
            return FakeResponse(200, self.PREVIEW_OK)
        return result

    # -- query helpers used by the assertions --

    def posts_to(self, fragment: str) -> list[tuple[str, str, dict]]:
        return [c for c in self.calls if c[0] == "POST" and fragment in c[1]]

    @staticmethod
    def body_of(call: tuple[str, str, dict]) -> dict:
        """Pull the JSON body out of a recorded call, however it was passed.

        ``placeOrder`` goes out as ``json=``; the positions replay goes out as
        raw ``data=`` bytes so it stays byte-identical to what the page sent.
        """
        _, _, kwargs = call
        if "json" in kwargs:
            return kwargs["json"]
        raw = kwargs.get("data")
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode()
        if isinstance(raw, str):
            return json.loads(raw)
        raise AssertionError(f"no JSON body on recorded call: {sorted(kwargs)}")


class BrowserForbidden(Exception):
    """Raised instead of ever launching a real browser.

    Deliberately not ``AssertionError``: ``FidelitySession._harvest_locked``
    catches broad exceptions and converts them to ``False``, so an
    ``AssertionError`` raised here would be swallowed and could look like a
    pass. Tests assert on ``BrowserTripwire.constructed`` rather than relying on
    this propagating.
    """


class BrowserTripwire:
    """Counts browser construction attempts and refuses to perform one."""

    def __init__(self) -> None:
        self.constructed = 0

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.constructed += 1
        raise BrowserForbidden("no test in this module may launch a browser")


# --- Fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_rate_limit_sleep(monkeypatch):
    """The rate limiter is real plumbing; waiting on it only slows the suite."""
    from brokers import base

    async def _instant(*_args) -> None:
        return None

    monkeypatch.setattr(base.rate_limiter, "wait_if_needed", _instant)


@pytest.fixture(autouse=True)
def fresh_process_push_login(monkeypatch):
    """Each test is its own process as far as the once-per-process push login goes."""
    monkeypatch.setattr(fidelity, "_push_login_outcome", None)


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    """Tripwire on the browser constructor, for every test in this module.

    ``FidelitySession._harvest_locked`` imports ``create_browser`` from
    ``browser_utils`` inside the function body (so the L0 hot path never pulls
    zendriver in at all), which means the module attribute is the seam.
    """
    tripwire = BrowserTripwire()
    monkeypatch.setattr(browser_utils, "create_browser", tripwire)
    return tripwire


# The 10-key body cannot be minimised — `{"accts": [...]}` alone and `{}` both
# return 500 — and it is stored verbatim as a string so the replay is
# byte-identical. The exact contents do not matter here, only that it round-trips.
POSITIONS_BODY = json.dumps(
    {"accts": ["X11111111", "X22222222"], "posSortAttribute": "SYMBOL"}
)


@pytest.fixture
def seeded_session(tmp_path, broker_sessions):
    """The session ``get_fidelity_session`` would have produced.

    No test here performs credential or session I/O. The cookie jar and context file are real files under ``tmp_path`` — ``tokens/``
    is never read or written.
    """
    cookies_path = tmp_path / "fidelity_cookies.pkl"
    ctx_path = tmp_path / "fidelity_ctx.json"

    # A zendriver jar is a list of cookie objects; the dict shape is read by the
    # same duck-typed branch. `expires=-1` marks a session cookie (never stale).
    cookies_path.write_bytes(
        pickle.dumps(
            [
                {
                    "name": "SESSION",
                    "value": "fake-session-cookie",
                    "domain": "digital.fidelity.com",
                    "expires": -1,
                },
                {
                    "name": "other",
                    "value": "fake",
                    "domain": ".fidelity.com",
                    "expires": -1,
                },
            ]
        )
    )
    ctx_path.write_text(
        json.dumps(
            {
                "csrf_token": "fake-csrf-token",
                # Fidelity issues a SEPARATE token per front-end app. The
                # positions token 403s on every /trade-equity/ endpoint, so an
                # order path needs its own. Seeding it here keeps these tests
                # off the browser harvest path.
                "trade_csrf_token": "fake-trade-csrf-token",
                "trade_token_harvested_at": time.time(),
                "positions_body": POSITIONS_BODY,
                "harvested_at": time.time(),
            }
        )
    )

    state = fidelity.FidelitySession(cookies_path=cookies_path, ctx_path=ctx_path)
    broker_sessions["Fidelity"] = {
        "username": "fake-user",
        "password": "fake-pass",
        "session": state,
        "cookies_path": str(cookies_path),
        "ctx_path": str(ctx_path),
    }
    return state


@pytest.fixture
def fake_http(monkeypatch):
    """Return a factory installing a :class:`RecordingHttp` on the module."""

    def install(handler: Callable[[str, str, dict], Any]) -> RecordingHttp:
        recorder = RecordingHttp(handler)
        monkeypatch.setattr(fidelity, "curl_requests", recorder)
        return recorder

    return install


# --- Fake payloads ----------------------------------------------------------

# Shaped like Fidelity's positions grid: real positions interleaved with the
# core (cash sweep) row, per-account headers, totals, and layout spacers. Only
# the POSITION rows are holdings. Note `actNam`, not `actName` — that is the key
# `_accounts_from_rows` reads.
POSITIONS_PAYLOAD: dict[str, Any] = {
    "rowData": [
        {"rowType": "ACCOUNT", "actNum": "X11111111", "actNam": "Individual"},
        {
            "rowType": "POSITION",
            "sym": "AAPL",
            "qty": 3.0,
            "cstBasStk": 150.0,
            "curVal": 600.0,
            "lstPrStk": 200.0,
            "actNum": "X11111111",
        },
        {
            "rowType": "POSITION_CORE",
            "sym": "SPAXX",
            "qty": 1234.56,
            "cstBasStk": 1234.56,
            "curVal": 1234.56,
            "lstPrStk": 1.0,
            "actNum": "X11111111",
        },
        {"rowType": "ACCOUNT_TOTAL", "actNum": "X11111111", "curVal": 1834.56},
        {"rowType": "SPACER"},
        {"rowType": "ACCOUNT", "actNum": "X22222222", "actNam": "Roth IRA"},
        {
            "rowType": "POSITION",
            "sym": "TSLA",
            "qty": 1.0,
            "cstBasStk": 300.0,
            "curVal": 250.0,
            "lstPrStk": 250.0,
            "actNum": "X22222222",
        },
        {"rowType": "ACCOUNT_TOTAL", "actNum": "X22222222", "curVal": 250.0},
        {"rowType": "GRAND_TOTAL", "curVal": 2084.56},
    ]
}

ACCOUNTS = ["X11111111", "X22222222"]


def _ok_positions(method, url, kwargs):
    """A handler that answers every positions read successfully."""
    if "positions" in url:
        return FakeResponse(200, POSITIONS_PAYLOAD)
    return FakeResponse(200, {})


def _trade_handler(place_order_response: Any = None):
    """Answer the positions read, then the placeOrder, both successfully.

    ``trade()`` runs the account-discovery positions read *before* the order, so
    a handler that only knows about placeOrder never gets that far.
    """
    payload = place_order_response or {"orderNumber": "12345678"}

    def handler(method, url, kwargs):
        if "placeOrder" in url:
            return FakeResponse(200, payload)
        if "positions" in url:
            return FakeResponse(200, POSITIONS_PAYLOAD)
        return FakeResponse(200, {})

    return handler


def _place_order_details(http: RecordingHttp) -> list[dict]:
    """Every ``orderDetails`` dict recorded against the placeOrder endpoint."""
    return [http.body_of(call)["orderDetails"] for call in http.posts_to("placeOrder")]


# ===========================================================================
# 1. Path-only authentication detection (regression)
# ===========================================================================


class TestPathOnlyAuthentication:
    """The exact false-PASS the live cookie probe hit on 2026-08-29."""

    def test_logged_out_bounce_does_not_read_as_the_positions_page(self):
        # /prgw/digital/signin/retail?AuthRedUrl=<positions URL>. A substring
        # test against the whole URL matches the destination inside the query
        # string and calls this a successful landing. It is a login page.
        assert fidelity._is_positions_path(BOUNCE_URL) is False

    def test_logged_out_bounce_reads_as_a_login_path(self):
        assert fidelity._is_login_path(BOUNCE_URL) is True

    def test_real_positions_url_reads_as_the_positions_page(self):
        assert fidelity._is_positions_path(POSITIONS_PAGE_URL) is True
        assert fidelity._is_login_path(POSITIONS_PAGE_URL) is False

    def test_positions_url_with_a_query_string_still_reads_as_positions(self):
        assert fidelity._is_positions_path(f"{POSITIONS_PAGE_URL}?foo=bar") is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://digital.fidelity.com/prgw/digital/login/full-page",
            "https://digital.fidelity.com/prgw/digital/signin/retail",
            # The same trap on the other login entry point.
            (
                "https://digital.fidelity.com/prgw/digital/login/full-page"
                "?AuthRedUrl=https://digital.fidelity.com/ftgw/digital/portfolio/positions"
            ),
        ],
    )
    def test_every_login_url_is_rejected(self, url):
        assert fidelity._is_login_path(url) is True
        assert fidelity._is_positions_path(url) is False

# ===========================================================================
# 2. The escalation ladder: L0 -> L1 -> retry -> loud L2
# ===========================================================================


class TestEscalationLadder:
    """L0 is pure HTTP, L1 is one unattended re-harvest, L2 is a human."""

    def test_l0_success_constructs_no_browser(self, fake_http, no_browser, seeded_session):
        """The hot path every CLI, TUI and MCP call takes touches no browser."""
        http = fake_http(_ok_positions)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())

        assert holdings, "L0 success must return holdings"
        assert no_browser.constructed == 0, "L0 is curl_cffi only"
        assert len(http.posts_to("positions")) == 1, "one positions POST, no retry"

    def test_l0_replays_the_cached_body_verbatim(self, fake_http, seeded_session):
        """The 10-key body is not derivable; it only ever comes from an L1 catch."""
        http = fake_http(_ok_positions)

        asyncio.run(registry.resolve_holdings("Fidelity")())

        call = http.posts_to("positions")[0]
        assert call[2]["data"] == POSITIONS_BODY.encode("utf-8")
        assert call[2]["impersonate"] == "chrome", (
            "Fidelity fronts an Akamai bot sensor; the TLS fingerprint is "
            "load-bearing exactly as it is for SoFi"
        )

    def test_403_escalates_to_l1_reharvest_then_retries_l0_exactly_once(
        self, monkeypatch, fake_http, no_browser, seeded_session
    ):
        """A 403 buys exactly one re-harvest and exactly one retry."""

        def handler(method, url, kwargs):
            if "positions" not in url:
                return FakeResponse(200, {})
            # First positions call is rejected; the retry after L1 succeeds.
            if len(http.posts_to("positions")) == 1:
                return FakeResponse(403, {"error": "forbidden"})
            return FakeResponse(200, POSITIONS_PAYLOAD)

        http = fake_http(handler)

        harvests: list[bool] = []

        async def fake_harvest(self, headless: bool = True) -> bool:
            """Stand in for the headless interception. Refreshes nothing —
            the seeded ctx file is already valid, so the retry can succeed."""
            harvests.append(headless)
            return True

        monkeypatch.setattr(fidelity.FidelitySession, "harvest", fake_harvest)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())

        assert len(harvests) == 1, "a 403 must trigger exactly one L1 re-harvest"
        assert harvests == [True], "L1 is headless; it uses no credentials"
        assert len(http.posts_to("positions")) == 2, (
            "exactly one retry after L1 — a second failure means the jar is "
            "dead, not stale"
        )
        assert holdings, "the retry succeeded, so holdings must come back"
        assert no_browser.constructed == 0, "the harvest was faked"

    def test_a_second_failure_after_reharvest_does_not_retry_again(
        self, monkeypatch, fake_http, seeded_session
    ):
        """The ladder terminates. No unbounded 403/harvest loop."""

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(403, {"error": "forbidden"})
            return FakeResponse(200, {})

        http = fake_http(handler)

        harvests: list[int] = []

        async def fake_harvest(self, headless: bool = True) -> bool:
            harvests.append(1)
            return True

        monkeypatch.setattr(fidelity.FidelitySession, "harvest", fake_harvest)

        with pytest.raises(fidelity.FidelityAuthRequired):
            asyncio.run(registry.resolve_holdings("Fidelity")())

        assert len(harvests) == 1, "one harvest, not one per attempt"
        assert len(http.posts_to("positions")) == 2, "two attempts total, then stop"

    def test_l1_failure_raises_loudly_and_names_the_login_command(
        self, fake_http, no_browser, seeded_session
    ):
        """L2 is a raise, never a silent empty result.

        Nothing is faked past the HTTP layer here: the real L1 path runs and
        dies at the browser tripwire, which is the same shape as a dead cookie
        jar. The post-split sweep treats absence of shares as a state to act on,
        so returning empty holdings instead of raising is dangerous — and the
        raise has to tell the operator what to run.
        """

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(403, {"error": "forbidden"})
            return FakeResponse(200, {})

        fake_http(handler)

        with pytest.raises(fidelity.FidelityAuthRequired) as excinfo:
            asyncio.run(registry.resolve_holdings("Fidelity")())

        message = str(excinfo.value)
        assert "fidelity-login" in message, (
            f"an L2 raise must name `./stockshotgun fidelity-login`; the "
            f"operator cannot act on {message!r}"
        )
        assert no_browser.constructed == 1, "L1 tried once, as designed"

    def test_l1_failure_without_login_credentials_attempts_no_login(
        self, fake_http, no_browser, seeded_session
    ):
        """With FIDELITY_USER/FIDELITY_PASS unset (conftest blanks them) a dead
        jar raises straight after L1: there is nothing to log in with, and a
        silent fall-through would turn "credentials expired" into an empty
        holdings list, the dangerous answer here. The push login that runs when
        they ARE set is ``TestHeadlessPushLogin``.
        """

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(403, {"error": "forbidden"})
            return FakeResponse(200, {})

        fake_http(handler)

        with pytest.raises(fidelity.FidelityAuthRequired):
            asyncio.run(registry.resolve_holdings("Fidelity")())

        assert no_browser.constructed == 1, (
            f"{no_browser.constructed} browser launches on a dead jar — the L1 "
            "re-harvest is one; a second would be a login attempt with no "
            "credentials to fill"
        )

    def test_a_200_that_landed_on_the_login_bounce_escalates(
        self, fake_http, no_browser, seeded_session
    ):
        """A logged-out positions POST can come back 200 after redirecting to
        /prgw/...?AuthRedUrl=<positions URL>. The destination in the query
        string must not read as success: the bounce escalates to L1 (here dying
        at the tripwire) and surfaces as an auth failure, not a generic error.
        """

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(200, None, url=BOUNCE_URL)
            return FakeResponse(200, {})

        fake_http(handler)

        with pytest.raises(fidelity.FidelityAuthRequired):
            asyncio.run(registry.resolve_holdings("Fidelity")())
        assert no_browser.constructed == 1, "the bounce bought one L1 re-harvest"

    def test_holdings_raise_rather_than_return_empty_when_the_session_is_dead(
        self, fake_http, seeded_session
    ):
        """Restated as the property that actually protects the sweep."""

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(403, {})
            return FakeResponse(200, {})

        fake_http(handler)

        with pytest.raises(fidelity.FidelityError):
            result = asyncio.run(registry.resolve_holdings("Fidelity")())
            pytest.fail(
                f"expected a raise; got {result!r}, which the sweep would read "
                "as 'the shares are gone'"
            )


# ===========================================================================
# 3. placeOrder body construction
# ===========================================================================


class TestPlaceOrderBody:
    """The 18-field ``orderDetails`` blob, as captured live on 2026-08-29."""

    @pytest.mark.parametrize("side,expected", [("buy", "B"), ("sell", "S")])
    def test_order_action_code_mirrors_order_action(
        self, fake_http, seeded_session, side, expected
    ):
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")(side, 1, "AAPL", None))

        details = _place_order_details(http)
        assert details, f"a {side} must issue a placeOrder"
        for leg in details:
            assert leg["orderAction"] == expected
            assert leg["orderActionCode"] == leg["orderAction"], (
                "Fidelity sets both fields to the same value; the live capture "
                "showed them moving together"
            )

    def test_market_order_leaves_limit_price_null(self, fake_http, seeded_session):
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        leg = _place_order_details(http)[0]
        assert leg["priceTypeCode"] == "M"
        assert leg["limitPrice"] is None, (
            "a market order must not carry a price; a fabricated limit is an "
            "order that never fills, and the sweep then reads it as sold"
        )

    def test_limit_order_sets_price_type_and_a_real_limit_price(
        self, fake_http, seeded_session
    ):
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", 12.34))

        leg = _place_order_details(http)[0]
        assert leg["priceTypeCode"] == "L", "a priced order is not a market order"
        assert leg["limitPrice"] is not None
        assert float(leg["limitPrice"]) == pytest.approx(12.34)

    def test_static_order_fields_match_the_live_capture(
        self, fake_http, seeded_session
    ):
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        leg = _place_order_details(http)[0]
        assert leg["qtyTypeCode"] == "S", "quantity is in shares"
        assert leg["tifCode"] == "D", "day order"
        assert leg["condition"] == "N", "no conditional"
        assert float(leg["qty"]) == pytest.approx(1.0)
        assert leg["previewInd"] is True
        assert leg["confInd"] is True
        assert leg["stopPrice"] is None
        assert leg["routeCode"] is None
        assert leg["acctTypeCode"] is None

    def test_each_order_targets_exactly_one_account(self, fake_http, seeded_session):
        """Unlike the positions read, an order carries a single ``acctNum``.

        Fidelity is registered ``account_scoped=False``,
        so the engine mints one leg token and
        records one leg outcome per call. Two candidate accounts are visible
        here; placing an order in both would put two live orders behind one
        unit of enforcement accounting — the N² hazard the registry calls out.
        """
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")("buy", 1, "AAPL", None))

        accounts = [leg["acctNum"] for leg in _place_order_details(http)]
        assert len(accounts) == 1, (
            f"one call, one live order — got {len(accounts)} against candidate "
            f"accounts {ACCOUNTS}"
        )
        assert accounts[0] in ACCOUNTS

    def test_a_sell_only_targets_accounts_that_hold_the_symbol(
        self, fake_http, seeded_session
    ):
        """AAPL sits in one account only; selling into the other is a rejection."""
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        accounts = [leg["acctNum"] for leg in _place_order_details(http)]
        assert accounts == ["X11111111"], (
            f"only the holding account may be sold into, got {accounts}"
        )


# ===========================================================================
# 4. confNum discipline — the duplicate-order guard
# ===========================================================================


class TestConfNumDiscipline:
    """``confNum`` is ours, so retries are our problem to get right."""

    def test_conf_num_is_eight_uppercase_alphanumerics(
        self, fake_http, seeded_session
    ):
        http = fake_http(_trade_handler())

        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        conf = _place_order_details(http)[0]["confNum"]
        assert isinstance(conf, str)
        assert len(conf) == 8, f"expected 8 characters, got {conf!r}"
        assert conf.isalnum(), f"expected alphanumeric, got {conf!r}"
        assert conf == conf.upper(), f"expected uppercase, got {conf!r}"

    def test_conf_num_comes_from_the_preview_response_not_from_us(
        self, fake_http, seeded_session
    ):
        """`confNum` is SERVER-issued. Inventing one gets the order refused.

        Nine live sells were rejected (codes 000972 / 098765) while returning
        HTTP 200, because they carried client-minted numbers. The ticket's own
        bundle settles it: it does
        ``baseOrderDetail.confNum = orderConfirmDetail.confNum``, copying the
        value out of a `previewSrvc` response and never generating one.
        """
        issued = "2C10ABCD"

        def handler(method, url, kwargs):
            if "previewSrvc" in url:
                return FakeResponse(200, {"preview": {
                    "orderConfirmDetail": {"respTypeCode": "V", "confNum": issued}}})
            return _trade_handler()(method, url, kwargs)

        http = fake_http(handler)
        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        legs = _place_order_details(http)
        assert len(legs) == 1
        assert legs[0]["confNum"] == issued, (
            f"placeOrder must carry the preview's confNum, got {legs[0]['confNum']!r}"
        )
        assert legs[0]["confInd"] is True

    def test_a_failed_preview_means_no_order_is_sent(self, fake_http, seeded_session):
        """A rejected preview must stop the flow before placeOrder."""

        def handler(method, url, kwargs):
            if "previewSrvc" in url:
                return FakeResponse(200, {"preview": {
                    "orderConfirmDetail": {"respTypeCode": "E"},
                    "orderConfirmMsgs": {"orderConfirmMessage": [
                        {"type": "error", "detail": "Code=000972,Text=nope"}]}}})
            return _trade_handler()(method, url, kwargs)

        http = fake_http(handler)
        ok = asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))
        assert ok is False
        assert not http.posts_to("placeOrder"), (
            "a rejected preview must not be followed by a live placeOrder"
        )

    def test_a_symbol_held_in_two_accounts_still_sells_only_once(
        self, fake_http, seeded_session
    ):
        """The duplicate-sell hazard at the account level, not the retry level.

        Both accounts hold AAPL here. One ``trade()`` call is one logical order
        and must produce one live order, or the operator's single approval has
        silently sold twice.
        """
        payload = {
            "rowData": [
                {"rowType": "ACCOUNT", "actNum": "X11111111", "actNam": "Individual"},
                {
                    "rowType": "POSITION",
                    "sym": "AAPL",
                    "qty": 3.0,
                    "lstPrStk": 200.0,
                    "actNum": "X11111111",
                },
                {"rowType": "ACCOUNT", "actNum": "X22222222", "actNam": "Roth IRA"},
                {
                    "rowType": "POSITION",
                    "sym": "AAPL",
                    "qty": 2.0,
                    "lstPrStk": 200.0,
                    "actNum": "X22222222",
                },
            ]
        }

        def handler(method, url, kwargs):
            if "placeOrder" in url:
                return FakeResponse(200, {"orderNumber": "12345678"})
            if "positions" in url:
                return FakeResponse(200, payload)
            return FakeResponse(200, {})

        http = fake_http(handler)

        asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        legs = _place_order_details(http)
        assert len(legs) == 1, (
            f"two holding accounts produced {len(legs)} live sell orders from "
            "one approved call"
        )
        assert len({leg["confNum"] for leg in legs}) == 1

    def test_trade_never_issues_a_second_place_order_after_a_timeout(
        self, fake_http, seeded_session
    ):
        """The single most important assertion in this file.

        A timeout or a connection reset is NOT evidence the order failed to
        reach Fidelity. An automatic retry there is a duplicate live order, and
        because the post-split sweep treats an unsold position as work to redo,
        a silent duplicate sell is the worst failure available in this system.
        Exactly one POST is attempted, and the call refuses to report success.
        """
        attempts: list[str] = []

        def handler(method, url, kwargs):
            if "placeOrder" in url:
                attempts.append(url)
                raise TimeoutError("connection reset after the request was sent")
            if "positions" in url:
                return FakeResponse(200, POSITIONS_PAYLOAD)
            return FakeResponse(200, {})

        fake_http(handler)

        # Selling AAPL targets exactly one account, so one leg == one POST.
        with pytest.raises(fidelity.FidelityOrderAmbiguous) as excinfo:
            asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        assert len(attempts) == 1, (
            f"placeOrder was attempted {len(attempts)} times after a timeout — "
            "an automatic retry here is a duplicate live order"
        )
        message = str(excinfo.value)
        assert "AMBIGUOUS" in message.upper(), (
            "an unresolved order must be reported as ambiguous, never as "
            f"placed or not placed. Got {message!r}"
        )

    def test_an_ambiguous_leg_carries_its_conf_num_for_reconciliation(
        self, fake_http, seeded_session
    ):
        """The operator reconciles against the value, so it must be in the raise."""
        sent: list[dict] = []

        def handler(method, url, kwargs):
            if "placeOrder" in url:
                sent.append(kwargs["json"]["orderDetails"])
                raise TimeoutError("no response")
            if "positions" in url:
                return FakeResponse(200, POSITIONS_PAYLOAD)
            return FakeResponse(200, {})

        fake_http(handler)

        with pytest.raises(fidelity.FidelityOrderAmbiguous) as excinfo:
            asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        assert sent, "the order was actually sent"
        assert sent[0]["confNum"] in str(excinfo.value), (
            "without the confNum in the error, there is nothing to match "
            "against Fidelity's order history"
        )

    def test_a_definite_rejection_is_not_ambiguous_and_is_not_retried(
        self, fake_http, seeded_session
    ):
        """A clean HTTP rejection is a *known* outcome — report it, do not resend."""
        attempts: list[str] = []

        def handler(method, url, kwargs):
            if "placeOrder" in url:
                attempts.append(url)
                return FakeResponse(400, {"error": "rejected"})
            if "positions" in url:
                return FakeResponse(200, POSITIONS_PAYLOAD)
            return FakeResponse(200, {})

        fake_http(handler)

        result = asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

        assert len(attempts) == 1, "a rejection is not a reason to resend"
        assert result is False, "no leg confirmed, and the outcome is known"


# ===========================================================================
# 5. Holdings parsing
# ===========================================================================


def _all_positions(holdings: dict[str, list[dict]]) -> list[dict]:
    return [row for rows in holdings.values() for row in rows]


class TestHoldingsParsing:
    """Only ``POSITION`` rows are holdings. Everything else is grid furniture."""

    def test_only_position_rows_are_returned(self, fake_http, seeded_session):
        fake_http(_ok_positions)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())
        symbols = {row["symbol"] for row in _all_positions(holdings)}

        assert symbols == {"AAPL", "TSLA"}, (
            "exactly the POSITION rows. POSITION_CORE is the cash sweep, and "
            "ACCOUNT / ACCOUNT_TOTAL / SPACER / GRAND_TOTAL are furniture. Got "
            f"{sorted(symbols)}"
        )

    def test_the_core_cash_sweep_is_never_a_holding(self, fake_http, seeded_session):
        """Called out on its own because selling it is a real, harmful action."""
        fake_http(_ok_positions)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())

        assert "SPAXX" not in {row["symbol"] for row in _all_positions(holdings)}

    def test_positions_are_keyed_by_the_rows_account_number(
        self, fake_http, seeded_session
    ):
        fake_http(_ok_positions)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())

        assert sorted(holdings) == sorted(ACCOUNTS)
        assert [r["symbol"] for r in holdings["X11111111"]] == ["AAPL"]
        assert [r["symbol"] for r in holdings["X22222222"]] == ["TSLA"]

    def test_position_fields_are_read_from_the_top_level_of_the_row(
        self, fake_http, seeded_session
    ):
        """``sym``/``qty``/``cstBasStk``/``curVal``/``lstPrStk``/``actNum`` are
        top-level keys on a POSITION row, and each maps to one normalised field."""
        fake_http(_ok_positions)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())
        aapl = holdings["X11111111"][0]  # actNum -> key

        assert aapl["symbol"] == "AAPL"  # sym
        assert aapl["quantity"] == pytest.approx(3.0)  # qty
        assert aapl["cost_basis"] == pytest.approx(150.0)  # cstBasStk
        assert aapl["current_value"] == pytest.approx(600.0)  # curVal
        assert aapl["price"] == pytest.approx(200.0)  # lstPrStk

    def test_nested_position_fields_are_not_picked_up(self, fake_http, seeded_session):
        """Guards the direction of the read: top level, not a nested blob."""
        payload = {
            "rowData": [
                {
                    "rowType": "POSITION",
                    "sym": "AAPL",
                    "qty": 3.0,
                    "lstPrStk": 200.0,
                    "actNum": "X11111111",
                    # A decoy that must not win over the top-level values.
                    "detail": {"sym": "DECOY", "qty": 999.0, "lstPrStk": 1.0},
                }
            ]
        }

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(200, payload)
            return FakeResponse(200, {})

        fake_http(handler)

        rows = _all_positions(asyncio.run(registry.resolve_holdings("Fidelity")()))
        assert [r["symbol"] for r in rows] == ["AAPL"]
        assert rows[0]["quantity"] == pytest.approx(3.0)

    def test_ticker_filter_narrows_to_one_symbol(self, fake_http, seeded_session):
        fake_http(_ok_positions)

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")("AAPL"))
        symbols = {row["symbol"] for row in _all_positions(holdings)}

        assert symbols == {"AAPL"}
        assert "X22222222" not in holdings, (
            "an account with no matching position drops out entirely"
        )

    def test_a_payload_with_no_rows_raises_rather_than_returning_empty(
        self, fake_http, seeded_session
    ):
        """An unrecognised payload is not the same as "you hold nothing"."""

        def handler(method, url, kwargs):
            if "positions" in url:
                return FakeResponse(200, {"unexpected": "shape"})
            return FakeResponse(200, {})

        fake_http(handler)

        with pytest.raises(fidelity.FidelityError):
            asyncio.run(registry.resolve_holdings("Fidelity")())


class TestLiveWireFormat:
    """Regression tests for the ACTUAL shape Fidelity returns.

    The fixtures elsewhere in this file use flat scalars (`"sym": "AAPL"`,
    `"qty": 1`). Real Fidelity never sends that. The first live read against a
    funded account on 2026-08-29 produced a table where every symbol was the
    repr of a dict and every number was 0.0, because:

      * `sym` is `{"name", "cusip", "desc"}`, not a string;
      * numeric cells are `{"val": 1.23, "disp": "$1.23"}`, not scalars;
      * column keys are NOT stable across calls -- the same account returned
        `cstBasStk`/`lstPrStk` on one call and `cstBasShr`/`cstBasTot`/`lstPrc`
        on the next, because the request body carries the operator's saved
        column configuration.

    These tests pin the real format so the flat-scalar fixtures can never again
    be the only thing standing behind this parser.
    """

    @staticmethod
    def _payload(row: dict[str, Any]) -> dict[str, Any]:
        return {"rowData": [dict(row, rowType="POSITION", actNum="X1")]}

    def _holdings(self, fake_http, seeded_session, row):
        fake_http(lambda method, url, kwargs: FakeResponse(200, self._payload(row)))
        return asyncio.run(registry.resolve_holdings("Fidelity")())["X1"][0]

    def test_symbol_is_read_from_the_sym_dict_not_stringified(
        self, fake_http, seeded_session
    ):
        out = self._holdings(fake_http, seeded_session, {
            "sym": {"name": "ENVB", "cusip": "29405E505", "desc": "ENVERIC"},
            "qty": {"val": 1, "disp": "1"},
        })
        assert out["symbol"] == "ENVB", (
            "str() on the sym dict yields its repr; that shipped once and made "
            f"every holding unmatchable. Got {out['symbol']!r}"
        )

    def test_an_unlisted_security_falls_back_to_its_cusip(
        self, fake_http, seeded_session
    ):
        out = self._holdings(fake_http, seeded_session, {
            "sym": {"name": "", "cusip": "82452L500", "desc": "SHIFTPIXY"},
            "qty": {"val": 1, "disp": "1"},
        })
        assert out["symbol"] == "82452L500"

    def test_wrapped_numeric_cells_use_val_not_zero(self, fake_http, seeded_session):
        out = self._holdings(fake_http, seeded_session, {
            "sym": {"name": "VTI"},
            "qty": {"val": 1.337, "disp": "1.337"},
            "lstPrc": {"val": 379.36, "disp": "$379.36"},
            "curVal": {"val": 507.20, "disp": "$507.20"},
            "cstBasTot": {"val": 402.16, "disp": "$402.16"},
        })
        assert out["quantity"] == 1.337
        assert out["price"] == 379.36
        assert out["current_value"] == 507.20
        assert out["cost_basis"] == 402.16

    def test_renamed_columns_still_parse(self, fake_http, seeded_session):
        """The older key spelling must keep working; the names are not stable."""
        out = self._holdings(fake_http, seeded_session, {
            "sym": {"name": "QTI"},
            "qty": {"val": 1, "disp": "1"},
            "lstPrStk": {"val": 3.09, "disp": "$3.09"},
            "cstBasStk": {"val": 2.32, "disp": "$2.32"},
        })
        assert out["price"] == 3.09
        assert out["cost_basis"] == 2.32


class TestRealRejectionContract:
    """The response body Fidelity actually returns for a REJECTED order.

    Captured live 2026-08-29. Fidelity answers **HTTP 200** for a rejection and
    puts the verdict in the body. `_order_outcome` previously treated any
    unrecognised 200 as success, so nine rejected sells were reported as placed
    and only the operator noticing them missing on the mobile app caught it.
    """

    REJECTION = {
        "place": {
            "acctNum": "X1",
            "orderConfirmMsgs": {
                "orderConfirmMessage": [
                    {
                        "message": "other",
                        "detail": "Code=000972,Text=We are unable to process your "
                                  "order at this time. Please try again.,Source=",
                        "source": "EquityOptionPlace",
                        "code": "2999",
                        "type": "error",
                    }
                ]
            },
            "orderConfirmDetail": {
                "respTypeCode": "E",
                "errorCategories": ["UNKNOWN"],
                "acctNum": "X1",
                "priceDetail": {"price": 0, "bidPrice": 0, "askPrice": 0},
            },
        }
    }

    def _sell(self, fake_http, place_response):
        http = fake_http(_trade_handler(place_response))
        return http, asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

    def test_a_200_rejection_is_reported_as_failure_not_success(
        self, fake_http, seeded_session, capsys
    ):
        http, ok = self._sell(fake_http, self.REJECTION)
        assert ok is False, (
            "HTTP 200 with respTypeCode 'E' is a REJECTION. Reading it as success "
            "is the exact bug that reported nine unplaced orders as placed."
        )
        assert not http.posts_to("orderStatus"), "a rejection is not re-read as placed"
        assert "unable to process" in capsys.readouterr().out.lower(), (
            "the operator must see Fidelity's own rejection text"
        )

    def test_an_unrecognised_place_body_is_ambiguous_not_success(
        self, fake_http, seeded_session
    ):
        with pytest.raises(fidelity.FidelityOrderAmbiguous):
            self._sell(fake_http, {"place": {"acctNum": "X1"}})

    def test_a_clean_place_body_is_success(self, fake_http, seeded_session):
        _, ok = self._sell(
            fake_http, {"place": {"orderConfirmDetail": {"respTypeCode": "S"}}}
        )
        assert ok is True


class TestOrderStatusConfirmation:
    """A success claim must survive asking Fidelity whether the order exists.

    Nine sells were reported placed on the strength of an HTTP 200 and none of
    them existed. `_place_one` now re-reads the order by confirmation number
    before standing behind a success.
    """

    STATUS_OK = {"orderA": {"isNotFound": False, "details": {"order": {"orderDetails": {
        "orderDetail": [{
            "acctNum": "X1",
            "statusDetail": {"statusDesc": "Open", "decodeStatus": "OPEN",
                             "cancelableInd": True,
                             "amountDetail": {"qty": 0, "qtyExec": 0, "qtyRemaining": 1}},
            "idDetail": {"confNum": "2C10TEST", "systemOrderId": "SYS1"},
            "baseOrderDetail": {"description": "Sell 1 Share of AAPL at Market (Day)",
                                "orderActionCode": "S", "qty": 1},
        }]}}}}}
    STATUS_MISSING = {"orderA": {"isNotFound": True}}

    def _handler(self, status_payload):
        def handler(method, url, kwargs):
            if "orderStatus" in url:
                return FakeResponse(200, status_payload)
            return _trade_handler()(method, url, kwargs)
        return handler

    def test_a_placed_order_is_confirmed_by_conf_num(self, fake_http, seeded_session):
        http = fake_http(self._handler(self.STATUS_OK))
        ok = asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))
        assert ok is True
        assert http.posts_to("orderStatus"), (
            "a success claim must be re-read against Fidelity, not inferred from HTTP 200"
        )

    def test_an_unfindable_order_is_ambiguous_not_success(self, fake_http, seeded_session):
        fake_http(self._handler(self.STATUS_MISSING))
        with pytest.raises(fidelity.FidelityOrderAmbiguous):
            asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None))

    def test_a_status_read_failure_does_not_invent_an_order_failure(
        self, fake_http, seeded_session
    ):
        """A read error is not evidence the order failed; it stays placed."""
        def handler(method, url, kwargs):
            if "orderStatus" in url:
                raise TimeoutError("status read died")
            return _trade_handler()(method, url, kwargs)
        fake_http(handler)
        assert asyncio.run(registry.resolve_trade("Fidelity")("sell", 1, "AAPL", None)) is True


def test_a_positions_reharvest_keeps_the_trade_token(tmp_path):
    """Two tokens are harvested separately; saving one must not drop the other
    (it did: every positions re-harvest forced another trade-token browser run)."""
    state = fidelity.FidelitySession(
        cookies_path=tmp_path / "jar.pkl", ctx_path=tmp_path / "ctx.json"
    )
    state.save_trade_token("trade-tok")
    state.save_ctx("positions-tok", "{}")
    ctx = state.load_ctx()
    assert ctx["trade_csrf_token"] == "trade-tok"
    assert ctx["csrf_token"] == "positions-tok"


def test_health_flags_a_saved_session_without_login_credentials(tmp_path, monkeypatch):
    """A jar alone reads as configured, but without FIDELITY_USER/FIDELITY_PASS
    a dead session cannot be re-established headlessly; health must say so."""
    jar = tmp_path / "jar.pkl"
    jar.write_bytes(b"")
    monkeypatch.setattr(fidelity, "COOKIES_PATH", jar)
    monkeypatch.delenv("FIDELITY_USER", raising=False)
    monkeypatch.delenv("FIDELITY_PASS", raising=False)

    ready, details, lines = asyncio.run(fidelity.fidelityHealth())
    assert ready is True
    assert details == {"session_saved": True, "login_credentials": False}
    assert len(lines) == 1 and "FIDELITY_USER/FIDELITY_PASS are not set" in lines[0]

    monkeypatch.setenv("FIDELITY_USER", "u")
    monkeypatch.setenv("FIDELITY_PASS", "p")
    assert asyncio.run(fidelity.fidelityHealth()) == (
        True,
        {"session_saved": True, "login_credentials": True},
        [],
    )


# ===========================================================================
# L2: headless push login (FIDELITY_USER/FIDELITY_PASS + a tap in the app)
# ===========================================================================

LOGIN_FORM = {"url": fidelity.LOGIN_URL, "buttons": [{"idx": 0, "id": "dom-login-button", "text": "Log in"}], "text": "Log in"}
PUSH_CHOICE = {
    "url": "https://digital.fidelity.com/prgw/digital/login/full-page",
    "buttons": [
        {"idx": 3, "id": "dom-push-primary-button", "text": "Send notification"},
        {"idx": 4, "id": "", "text": "Try another way"},
    ],
    "text": "To verify it's you, we'll send a notification to your Fidelity app.",
}
PUSH_WAITING = {
    "url": "https://digital.fidelity.com/prgw/digital/login/full-page",
    "buttons": [{"idx": 5, "id": "", "text": "Resend"}],
    "text": "We sent a notification to your device. Approve it to continue.",
}
LOGGED_IN = {"url": "https://digital.fidelity.com/ftgw/digital/portfolio/summary", "buttons": [], "text": "Summary"}
SMS_ONLY = {
    "url": "https://digital.fidelity.com/prgw/digital/login/full-page",
    "buttons": [{"idx": 7, "id": "dom-channel-list-primary-button", "text": "Text me the code at (XXX) XXX-1234"}],
    "text": "How should we send your security code?",
}


class FakeLoginBrowser:
    """Stands in for zendriver: counts launches; the page driving is faked separately."""

    def __init__(self) -> None:
        self.launched = 0
        self.saved_to: list[str] = []
        self.stopped = 0
        self.script: list[dict[str, Any]] = [LOGIN_FORM, PUSH_CHOICE, PUSH_WAITING, LOGGED_IN]
        self.snapshots_read = 0
        self.clicked: list[dict[str, Any]] = []
        self.submitted: list[tuple[str, str]] = []
        self.harvests: list[bool] = []

    async def create_browser(self, headless=None, **_: Any) -> Any:
        self.launched += 1
        assert headless is True, "the push login is headless by definition"
        return object()

    async def save_cookie_jar(self, browser: Any, path: Any, timeout: float = 15) -> None:
        self.saved_to.append(str(path))

    async def stop_browser(self, browser: Any, log: Any = None) -> None:
        self.stopped += 1


@pytest.fixture
def push_login(monkeypatch):
    """Fake browser + scripted 2FA pages; returns a recorder to drive and inspect.

    ``script`` is the sequence of page snapshots the login sees after pressing
    Log in; the last one repeats. Timeouts are shrunk and polling is instant.
    """
    monkeypatch.setenv("FIDELITY_USER", "fake-user")
    monkeypatch.setenv("FIDELITY_PASS", "fake-pass")
    monkeypatch.setattr(fidelity, "_PUSH_POLL_INTERVAL", 0)

    fake = FakeLoginBrowser()
    monkeypatch.setattr(browser_utils, "create_browser", fake.create_browser)
    monkeypatch.setattr(browser_utils, "save_cookie_jar", fake.save_cookie_jar)
    monkeypatch.setattr(browser_utils, "stop_browser", fake.stop_browser)

    async def open_login_page(browser: Any) -> Any:
        return "page"

    async def submit_credentials(page: Any, user: str, password: str) -> None:
        fake.submitted.append((user, password))

    async def page_snapshot(page: Any) -> dict[str, Any]:
        i = min(fake.snapshots_read, len(fake.script) - 1)
        fake.snapshots_read += 1
        return fake.script[i]

    async def click_control(page: Any, button: dict[str, Any]) -> None:
        fake.clicked.append(button)

    monkeypatch.setattr(fidelity, "_open_login_page", open_login_page)
    monkeypatch.setattr(fidelity, "_submit_credentials", submit_credentials)
    monkeypatch.setattr(fidelity, "_page_snapshot", page_snapshot)
    monkeypatch.setattr(fidelity, "_click_control", click_control)

    async def harvest(self, headless: bool = True) -> bool:
        """L1 fails on the dead jar; the harvest after a successful login works."""
        fake.harvests.append(headless)
        return bool(fake.saved_to)

    monkeypatch.setattr(fidelity.FidelitySession, "harvest", harvest)
    return fake


def _dead_until_login(fake: FakeLoginBrowser):
    """Positions 403 until the push login has saved a jar, then 200."""

    def handler(method, url, kwargs):
        if "positions" not in url:
            return FakeResponse(200, {})
        if fake.saved_to:
            return FakeResponse(200, POSITIONS_PAYLOAD)
        return FakeResponse(403, {"error": "forbidden"})

    return handler


class TestHeadlessPushLogin:
    def test_a_dead_jar_logs_in_with_a_push_and_retries_the_read_once(
        self, fake_http, push_login, seeded_session, capsys
    ):
        http = fake_http(_dead_until_login(push_login))

        holdings = asyncio.run(registry.resolve_holdings("Fidelity")())

        assert holdings, "the read after an approved login must return holdings"
        assert push_login.launched == 1
        assert push_login.submitted == [("fake-user", "fake-pass")]
        assert [b["id"] for b in push_login.clicked] == ["dom-push-primary-button"], (
            "the push option is chosen, and nothing else is clicked"
        )
        assert push_login.saved_to == [str(seeded_session.cookies_path)], (
            "the jar is saved where the session reads it"
        )
        assert push_login.harvests == [True, True], "L1, then the post-login harvest"
        assert len(http.posts_to("positions")) == 2, "the dead read, then one retry"
        out = capsys.readouterr().out
        assert "tap Approve" in out and f"{fidelity._PUSH_APPROVAL_TIMEOUT}s" in out
        assert "fake-pass" not in out and "fake-user" not in out

    def test_an_auto_sent_push_is_waited_on_without_a_click(
        self, fake_http, push_login, seeded_session
    ):
        push_login.script = [PUSH_WAITING, PUSH_WAITING, LOGGED_IN]
        fake_http(_dead_until_login(push_login))

        assert asyncio.run(registry.resolve_holdings("Fidelity")())
        assert push_login.clicked == []

    def test_the_push_option_behind_try_another_way_is_found(
        self, fake_http, push_login, seeded_session
    ):
        other_first = {
            "url": SMS_ONLY["url"],
            "buttons": SMS_ONLY["buttons"] + [{"idx": 8, "id": "", "text": "Try another way"}],
            "text": SMS_ONLY["text"],
        }
        push_login.script = [other_first, PUSH_CHOICE, PUSH_WAITING, LOGGED_IN]
        fake_http(_dead_until_login(push_login))

        assert asyncio.run(registry.resolve_holdings("Fidelity")())
        assert [b["text"] for b in push_login.clicked] == ["Try another way", "Send notification"]

    def test_an_unapproved_push_raises_and_names_the_manual_login(
        self, monkeypatch, fake_http, push_login, seeded_session
    ):
        monkeypatch.setattr(fidelity, "_PUSH_APPROVAL_TIMEOUT", 0)
        push_login.script = [PUSH_CHOICE, PUSH_WAITING]
        fake_http(_dead_until_login(push_login))

        with pytest.raises(fidelity.FidelityAuthRequired) as excinfo:
            asyncio.run(registry.resolve_holdings("Fidelity")())

        assert "not tapped" in str(excinfo.value)
        assert "fidelity-login" in str(excinfo.value)
        assert push_login.saved_to == [], "nothing is saved from an unapproved login"
        assert push_login.stopped == 1, "the browser is closed on failure"

    def test_sms_only_raises_and_never_asks_for_a_code(
        self, monkeypatch, fake_http, push_login, seeded_session
    ):
        monkeypatch.setattr(fidelity, "_PUSH_OFFER_TIMEOUT", 0)
        push_login.script = [SMS_ONLY]
        fake_http(_dead_until_login(push_login))

        with pytest.raises(fidelity.FidelityAuthRequired) as excinfo:
            asyncio.run(registry.resolve_holdings("Fidelity")())

        message = str(excinfo.value)
        assert "no push-notification option" in message
        assert "Text me the code" in message, "the options seen are reported"
        assert "1234" not in message, "digits on the 2FA page are redacted"
        assert push_login.clicked == [], "an SMS code is never requested"

    def test_rejected_credentials_raise_without_a_second_try(
        self, fake_http, push_login, seeded_session
    ):
        push_login.script = [
            {"url": fidelity.LOGIN_URL, "buttons": [], "text": "The username or password you entered is incorrect."}
        ]
        fake_http(_dead_until_login(push_login))

        with pytest.raises(fidelity.FidelityAuthRequired, match="rejected"):
            asyncio.run(registry.resolve_holdings("Fidelity")())
        assert len(push_login.submitted) == 1

    def test_the_push_login_runs_at_most_once_per_process(
        self, monkeypatch, fake_http, push_login, seeded_session
    ):
        """A dead session must not spam the phone: the second read raises at once."""
        monkeypatch.setattr(fidelity, "_PUSH_APPROVAL_TIMEOUT", 0)
        push_login.script = [PUSH_CHOICE, PUSH_WAITING]
        fake_http(_dead_until_login(push_login))

        for _ in range(2):
            with pytest.raises(fidelity.FidelityAuthRequired):
                asyncio.run(registry.resolve_holdings("Fidelity")())

        assert push_login.launched == 1
        assert len(push_login.submitted) == 1

    def test_concurrent_reads_on_a_dead_jar_share_one_push(
        self, fake_http, push_login, seeded_session
    ):
        fake_http(_dead_until_login(push_login))
        read = registry.resolve_holdings("Fidelity")

        async def both() -> list[Any]:
            return list(await asyncio.gather(read(), read()))

        results = asyncio.run(both())

        assert all(results), "both reads get holdings"
        assert push_login.launched == 1, "one login, one phone prompt"

    def test_a_crash_mid_login_raises_auth_required_and_spends_the_attempt(
        self, monkeypatch, fake_http, push_login, seeded_session
    ):
        async def broken(page: Any, user: str, password: str) -> None:
            raise RuntimeError("selector vanished")

        monkeypatch.setattr(fidelity, "_submit_credentials", broken)
        fake_http(_dead_until_login(push_login))

        with pytest.raises(fidelity.FidelityAuthRequired, match="RuntimeError"):
            asyncio.run(registry.resolve_holdings("Fidelity")())
        assert fidelity._push_login_outcome is False
        assert push_login.stopped == 1

    def test_the_session_probe_never_sends_a_push(
        self, fake_http, push_login, seeded_session
    ):
        """`fidelityAuthenticate` (TUI "Auth Browsers", validate) only probes."""
        fake_http(lambda method, url, kwargs: FakeResponse(200, {}, url=BOUNCE_URL))

        ok, reason = asyncio.run(
            fidelity.fidelityAuthenticate({"session": seeded_session})
        )

        assert ok is False and "fidelity-login" in reason
        assert push_login.launched == 0
