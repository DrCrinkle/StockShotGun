from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from brokers import webull  # noqa: E402


_ENV = {"WEBULL_APP_KEY": "us.testkey", "WEBULL_APP_SECRET": "testsecret"}


class WebullSignatureTest(unittest.TestCase):
    """The signed request must match Webull's wire format exactly.

    Webull's published docs advertise HMAC-SHA1 with an MD5 body digest, but
    their SDK unconditionally overrides the signer to HMAC-SHA256 with a
    SHA256 body digest, and the server only accepts the latter. This locks in
    the format that actually authenticates.
    """

    def _recompute(self, headers, uri, raw_body, query=None):
        sign_params = {
            k.lower(): v
            for k, v in headers.items()
            if k.lower()
            in {
                "x-app-key",
                "x-timestamp",
                "x-signature-version",
                "x-signature-algorithm",
                "x-signature-nonce",
            }
        }
        sign_params["host"] = "api.webull.com"
        for key, value in (query or {}).items():
            sign_params[key] = str(value)
        string_to_sign = uri + "&" + "&".join(
            f"{k}={v}" for k, v in sorted(sign_params.items())
        )
        if raw_body is not None:
            string_to_sign += (
                "&" + hashlib.sha256(raw_body.encode()).hexdigest().upper()
            )
        return base64.b64encode(
            hmac.new(
                (_ENV["WEBULL_APP_SECRET"] + "&").encode(),
                quote(string_to_sign, safe="").encode(),
                hashlib.sha256,
            ).digest()
        ).decode()

    def test_signature_uses_sha256_not_the_documented_sha1(self):
        with mock.patch.dict("os.environ", _ENV, clear=False):
            headers, raw_body = webull._sign("/openapi/account/list", query={})

        self.assertEqual(headers["x-signature-algorithm"], "HMAC-SHA256")
        self.assertEqual(headers["x-version"], "v2")
        self.assertIsNone(raw_body)
        self.assertEqual(
            headers["x-signature"],
            self._recompute(headers, "/openapi/account/list", None),
        )

    def test_body_is_signed_exactly_as_transmitted(self):
        """The returned body string must be the one that was hashed."""
        body = {"account_id": "A1", "new_orders": [{"symbol": "TSLA"}]}
        with mock.patch.dict("os.environ", _ENV, clear=False):
            headers, raw_body = webull._sign("/openapi/trade/order/place", body=body)

        # Compact separators, no spaces — re-serializing with defaults would
        # change the bytes and invalidate the signature.
        self.assertEqual(raw_body, json.dumps(body, separators=(",", ":")))
        self.assertEqual(
            headers["x-signature"],
            self._recompute(headers, "/openapi/trade/order/place", raw_body),
        )

    def test_missing_credentials_raise_rather_than_sign_blank(self):
        with mock.patch.dict(
            "os.environ", {"WEBULL_APP_KEY": "", "WEBULL_APP_SECRET": ""}, clear=False
        ):
            with self.assertRaises(RuntimeError):
                webull._sign("/openapi/account/list", query={})


class WebullOrderPayloadTest(unittest.TestCase):
    def test_market_order_omits_limit_price(self):
        order = webull._build_order("buy", 1, "tsla", None)
        self.assertEqual(order["order_type"], "MARKET")
        self.assertNotIn("limit_price", order)
        self.assertEqual(order["symbol"], "TSLA")
        self.assertEqual(order["side"], "BUY")
        self.assertEqual(order["quantity"], "1")

    def test_limit_order_carries_price(self):
        order = webull._build_order("sell", 2, "AAPL", 175.5)
        self.assertEqual(order["order_type"], "LIMIT")
        self.assertEqual(order["limit_price"], "175.5")
        self.assertEqual(order["side"], "SELL")

    def test_whole_share_quantity_has_no_trailing_decimal(self):
        self.assertEqual(webull._build_order("buy", 1.0, "X", None)["quantity"], "1")

    def test_limit_order_defaults_to_extended_hours(self):
        env = dict(os.environ)
        env.pop("WEBULL_TRADING_SESSION", None)
        with mock.patch.dict("os.environ", env, clear=True):
            order = webull._build_order("sell", 1, "X", 0.01)
        self.assertEqual(order["support_trading_session"], "ALL")

    def test_market_order_is_pinned_to_core(self):
        """Webull rejects ALL/NIGHT on market orders with OPENAPI_PARAM_ERR.

        Sending one anyway would guarantee a 417, so a market order falls back
        to CORE rather than being shaped into a certain rejection.
        """
        env = dict(os.environ)
        env.pop("WEBULL_TRADING_SESSION", None)
        with mock.patch.dict("os.environ", env, clear=True):
            order = webull._build_order("sell", 1, "X", None)
        self.assertEqual(order["support_trading_session"], "CORE")

    def test_session_is_configurable(self):
        with mock.patch.dict(
            "os.environ", {"WEBULL_TRADING_SESSION": "core"}, clear=False
        ):
            order = webull._build_order("sell", 1, "X", 0.01)
        self.assertEqual(order["support_trading_session"], "CORE")

    def test_unknown_session_falls_back_to_all(self):
        with mock.patch.dict(
            "os.environ", {"WEBULL_TRADING_SESSION": "WEEKENDS"}, clear=False
        ):
            order = webull._build_order("sell", 1, "X", 0.01)
        self.assertEqual(order["support_trading_session"], "ALL")


_FLAT_ENV = {
    "WEBULL_APP_KEY": "us.flatkey",
    "WEBULL_APP_SECRET": "flatsecret",
}
_TWO_PROFILES = json.dumps(
    [
        {"name": "main", "app_key": "us.k1", "app_secret": "s1"},
        {"name": "second", "app_key": "us.k2", "app_secret": "s2", "region": "hk"},
    ]
)


def _clean_env(**overrides):
    env = dict(os.environ)
    for key in (
        "WEBULL_PROFILES",
        "WEBULL_APP_KEY",
        "WEBULL_APP_SECRET",
        "WEBULL_API_REGION",
        "WEBULL_API_ACCOUNT_IDS",
        "WEBULL_TRADING_SESSION",
    ):
        env.pop(key, None)
    env.update(overrides)
    return env


class WebullProfileLoadingTest(unittest.TestCase):
    """Multiple logins mean multiple key pairs, each with its own token."""

    def test_flat_credentials_become_one_implicit_profile(self):
        with mock.patch.dict("os.environ", _clean_env(**_FLAT_ENV), clear=True):
            profiles = webull.load_profiles()
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["name"], "default")
        self.assertEqual(profiles[0]["app_key"], "us.flatkey")

    def test_profiles_array_is_parsed(self):
        with mock.patch.dict(
            "os.environ", _clean_env(WEBULL_PROFILES=_TWO_PROFILES), clear=True
        ):
            profiles = webull.load_profiles()
        self.assertEqual([p["name"] for p in profiles], ["main", "second"])
        self.assertEqual(profiles[1]["app_secret"], "s2")
        self.assertEqual(profiles[1]["region"], "hk")

    def test_profiles_array_wins_over_flat_pair(self):
        env = _clean_env(WEBULL_PROFILES=_TWO_PROFILES, **_FLAT_ENV)
        with mock.patch.dict("os.environ", env, clear=True):
            profiles = webull.load_profiles()
        self.assertEqual(len(profiles), 2)
        self.assertNotIn("us.flatkey", [p["app_key"] for p in profiles])

    def test_each_profile_gets_its_own_token_file(self):
        with mock.patch.dict(
            "os.environ", _clean_env(WEBULL_PROFILES=_TWO_PROFILES), clear=True
        ):
            profiles = webull.load_profiles()
        paths = {str(webull._token_path(p)) for p in profiles}
        self.assertEqual(len(paths), 2)

    def test_duplicate_names_are_disambiguated(self):
        raw = json.dumps(
            [
                {"name": "dup", "app_key": "us.k1", "app_secret": "s1"},
                {"name": "dup", "app_key": "us.k2", "app_secret": "s2"},
            ]
        )
        with mock.patch.dict("os.environ", _clean_env(WEBULL_PROFILES=raw), clear=True):
            profiles = webull.load_profiles()
        names = [p["name"] for p in profiles]
        self.assertEqual(len(set(names)), 2, f"token files would collide: {names}")

    def test_entries_without_a_key_pair_are_dropped(self):
        raw = json.dumps(
            [
                {"name": "good", "app_key": "us.k1", "app_secret": "s1"},
                {"name": "broken", "app_key": "us.k2"},
            ]
        )
        with mock.patch.dict("os.environ", _clean_env(WEBULL_PROFILES=raw), clear=True):
            profiles = webull.load_profiles()
        self.assertEqual([p["name"] for p in profiles], ["good"])

    def test_malformed_json_falls_back_to_flat_pair(self):
        env = _clean_env(WEBULL_PROFILES="{not json", **_FLAT_ENV)
        with mock.patch.dict("os.environ", env, clear=True):
            profiles = webull.load_profiles()
        self.assertEqual([p["name"] for p in profiles], ["default"])

    def test_no_credentials_yields_no_profiles(self):
        with mock.patch.dict("os.environ", _clean_env(), clear=True):
            self.assertEqual(webull.load_profiles(), [])

    def test_each_profile_signs_with_its_own_secret(self):
        with mock.patch.dict(
            "os.environ", _clean_env(WEBULL_PROFILES=_TWO_PROFILES), clear=True
        ):
            profiles = webull.load_profiles()
            first, _ = webull._sign("/openapi/account/list", profile=profiles[0])
            second, _ = webull._sign("/openapi/account/list", profile=profiles[1])
        self.assertEqual(first["x-app-key"], "us.k1")
        self.assertEqual(second["x-app-key"], "us.k2")
        self.assertNotEqual(first["x-signature"], second["x-signature"])


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class WebullTradeStatusTest(unittest.IsolatedAsyncioTestCase):
    """A broker-side rejection must never be counted as a placed order.

    Webull returns HTTP 200 with an ``error_code`` body for rejections, so
    status-code-only success checks would report a phantom fill.
    """

    async def _trade_with(self, response):
        session = {"token": "tok", "account_ids": ["A1"]}
        with (
            mock.patch.object(webull, "_request", return_value=response),
            mock.patch(
                "brokers.session_manager.session_manager.get_session",
                return_value=session,
            ),
        ):
            return await webull.webullTrade(session, "buy", 1, "TSLA", None)

    async def test_error_code_body_is_not_success(self):
        result = await self._trade_with(
            _FakeResponse(200, {"error_code": "TRADE_REJECTED", "message": "nope"})
        )
        self.assertFalse(result)

    async def test_non_200_is_not_success(self):
        result = await self._trade_with(_FakeResponse(400, {"message": "bad request"}))
        self.assertFalse(result)

    async def test_clean_response_is_success(self):
        result = await self._trade_with(_FakeResponse(200, {"order_id": "O1"}))
        self.assertTrue(result)


class WebullTokenRefreshTest(unittest.IsolatedAsyncioTestCase):
    """Renew before expiry, and never discard a good token on a bad refresh."""

    def _token(self, days_out, status="NORMAL"):
        when = datetime.now(timezone.utc) + timedelta(days=days_out)
        return {
            "token": "old-token",
            "status": status,
            "expires": int(when.timestamp() * 1000),
        }

    def test_expiry_is_parsed_from_milliseconds(self):
        parsed = webull._token_expiry(self._token(10))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertAlmostEqual(
            (parsed - datetime.now(timezone.utc)).days, 9, delta=1
        )

    def test_fresh_token_is_not_refreshed(self):
        self.assertFalse(webull._needs_refresh(self._token(10)))

    def test_near_expiry_token_is_refreshed(self):
        self.assertTrue(webull._needs_refresh(self._token(1)))

    def test_missing_expiry_never_triggers_refresh(self):
        self.assertFalse(webull._needs_refresh({"token": "t", "status": "NORMAL"}))

    async def _ensure_with(self, cached, refresh_response):
        profile = {"name": "default", "app_key": "k", "app_secret": "s"}
        saved = {}
        with (
            mock.patch.object(webull, "_load_token", return_value=cached),
            mock.patch.object(webull, "_refresh_token", return_value=refresh_response),
            mock.patch.object(
                webull, "_save_token", side_effect=lambda p, d: saved.update(d)
            ),
        ):
            token = await webull.ensure_token(profile, interactive=False)
        return token, saved

    async def test_successful_refresh_replaces_the_token(self):
        new = {
            "token": "new-token",
            "status": "NORMAL",
            "expires": int(
                (datetime.now(timezone.utc) + timedelta(days=15)).timestamp() * 1000
            ),
        }
        token, saved = await self._ensure_with(self._token(1), new)
        self.assertEqual(token, "new-token")
        self.assertEqual(saved.get("token"), "new-token")

    async def test_failed_refresh_keeps_the_working_token(self):
        """A refresh that returns nothing must not strand us without a token."""
        token, saved = await self._ensure_with(self._token(1), None)
        self.assertEqual(token, "old-token")
        self.assertEqual(saved, {})

    async def test_unverified_refresh_result_is_not_adopted(self):
        token, saved = await self._ensure_with(
            self._token(1), {"token": "new-token", "status": "PENDING"}
        )
        self.assertEqual(token, "old-token")
        self.assertEqual(saved, {})

    async def test_healthy_token_skips_refresh_entirely(self):
        called = []

        async def should_not_run(*a, **k):
            called.append(1)
            return None

        profile = {"name": "default", "app_key": "k", "app_secret": "s"}
        with (
            mock.patch.object(webull, "_load_token", return_value=self._token(10)),
            mock.patch.object(webull, "_refresh_token", side_effect=should_not_run),
        ):
            token = await webull.ensure_token(profile, interactive=False)
        self.assertEqual(token, "old-token")
        self.assertEqual(called, [])


class WebullMultiProfileFanoutTest(unittest.IsolatedAsyncioTestCase):
    """Every account of every login must get its own order, signed by that login."""

    async def test_trade_fans_out_across_profiles_and_accounts(self):
        session = {
            "profiles": [
                {
                    "name": "main",
                    "token": "tok1",
                    "account_ids": ["A1", "A2"],
                    "profile": {"name": "main", "app_key": "us.k1", "region": "us"},
                },
                {
                    "name": "second",
                    "token": "tok2",
                    "account_ids": ["B1"],
                    "profile": {"name": "second", "app_key": "us.k2", "region": "us"},
                },
            ]
        }
        calls = []

        async def fake_request(method, uri, **kwargs):
            calls.append(
                {
                    "account_id": kwargs["body"]["account_id"],
                    "token": kwargs["access_token"],
                    "app_key": kwargs["profile"]["app_key"],
                }
            )
            return _FakeResponse(200, {"order_id": "O"})

        with (
            mock.patch.object(webull, "_request", side_effect=fake_request),
            mock.patch(
                "brokers.session_manager.session_manager.get_session",
                return_value=session,
            ),
        ):
            result = await webull.webullTrade(session, "buy", 1, "TSLA", None)

        self.assertTrue(result)
        self.assertEqual([c["account_id"] for c in calls], ["A1", "A2", "B1"])
        # Each leg must carry the token and key of its own login, not the first.
        self.assertEqual([c["token"] for c in calls], ["tok1", "tok1", "tok2"])
        self.assertEqual([c["app_key"] for c in calls], ["us.k1", "us.k1", "us.k2"])

    async def test_holdings_are_keyed_by_profile_when_multiple_logins(self):
        session = {
            "profiles": [
                {"name": "main", "token": "t1", "account_ids": ["A1"], "profile": {}},
                {"name": "second", "token": "t2", "account_ids": ["A1"], "profile": {}},
            ]
        }

        async def fake_request(method, uri, **kwargs):
            return _FakeResponse(200, [{"symbol": "TSLA", "quantity": "1"}])

        with (
            mock.patch.object(webull, "_request", side_effect=fake_request),
            mock.patch(
                "brokers.session_manager.session_manager.get_session",
                return_value=session,
            ),
        ):
            holdings = await webull.webullGetHoldings(session)

        # Same account id under two logins must not collapse into one key.
        self.assertEqual(sorted(holdings), ["main:A1", "second:A1"])


if __name__ == "__main__":
    unittest.main()


def test_health_probe_without_credentials_is_not_ready(monkeypatch):
    for var in ("WEBULL_PROFILES", "WEBULL_APP_KEY", "WEBULL_APP_SECRET"):
        monkeypatch.delenv(var, raising=False)
    ready, details, lines = asyncio.run(webull.webullHealth(mock=True))
    assert ready is False
    assert "No Webull credentials configured" in details["init_error"]
    assert any(line.startswith("init error:") for line in lines)
