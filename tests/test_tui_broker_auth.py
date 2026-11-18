"""The TUI's "Auth Browsers" button: what each broker's authenticate hook
reports. A broker whose hook went missing reads as "skipped", so each
per-broker case below also guards that the hook is still declared."""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from brokers.browser_utils import BrowserBrokerClient
from tui.broker_auth import authenticate_broker, log_in_and_authenticate


class FidelityAuthTest(unittest.TestCase):
    """Fidelity must never be auto-logged-in.

    Its login answers an MFA challenge no headless browser can satisfy, and a
    silent fall-through surfaces as an empty holdings list, which the post-split
    sweep reads as a state to act on.
    """

    def test_live_session_reports_ready(self):
        with mock.patch(
            "brokers.fidelity.fidelityValidate",
            new=mock.AsyncMock(return_value=(True, "")),
        ):
            status, message = asyncio.run(authenticate_broker("Fidelity", {"session": object()}))
        self.assertEqual(status, "ready")

    def test_expired_session_fails_with_the_relogin_command(self):
        reason = "Fidelity session expired; run ./stockshotgun fidelity-login"
        with mock.patch(
            "brokers.fidelity.fidelityValidate",
            new=mock.AsyncMock(return_value=(False, reason)),
        ):
            status, message = asyncio.run(authenticate_broker("Fidelity", {"session": object()}))
        self.assertEqual(status, "failed")
        self.assertIn("fidelity-login", message)

    def test_validate_raising_is_reported_not_propagated(self):
        with mock.patch(
            "brokers.fidelity.fidelityValidate",
            new=mock.AsyncMock(side_effect=RuntimeError("cookie jar unreadable")),
        ):
            status, message = asyncio.run(authenticate_broker("Fidelity", {"session": object()}))
        self.assertEqual(status, "failed")
        self.assertIn("cookie jar unreadable", message)


class WebullAuthTest(unittest.TestCase):
    def test_verified_token_is_ready(self):
        status, _ = asyncio.run(authenticate_broker("Webull", {"token": "abc123"}))
        self.assertEqual(status, "ready")

    def test_missing_token_points_at_the_mint_command(self):
        status, message = asyncio.run(authenticate_broker("Webull", {"token": "   "}))
        self.assertEqual(status, "failed")
        self.assertIn("webull-token", message)


class SofiAuthTest(unittest.TestCase):
    def test_cookies_returned_is_ready(self):
        with mock.patch(
            "brokers.sofi._sofi_get_cookies",
            new=mock.AsyncMock(return_value={"SOFI_SESSION": "x"}),
        ):
            status, _ = asyncio.run(authenticate_broker("SoFi", {"username": "u"}))
        self.assertEqual(status, "ready")

    def test_no_cookies_is_failed(self):
        with mock.patch(
            "brokers.sofi._sofi_get_cookies", new=mock.AsyncMock(return_value=None)
        ):
            status, _ = asyncio.run(authenticate_broker("SoFi", {"username": "u"}))
        self.assertEqual(status, "failed")

    def test_exception_is_reported_not_propagated(self):
        with mock.patch(
            "brokers.sofi._sofi_get_cookies",
            new=mock.AsyncMock(side_effect=RuntimeError("browser died")),
        ):
            status, message = asyncio.run(authenticate_broker("SoFi", {"username": "u"}))
        self.assertEqual(status, "failed")
        self.assertIn("browser died", message)


class _FakeBrowserClient(BrowserBrokerClient):
    """A browser broker client whose login is scripted instead of driven."""

    def __init__(self, fail=None):
        super().__init__("user", "pass")
        self.logins = 0
        self.fail = fail

    async def _authenticate(self):
        self.logins += 1
        if self.fail:
            raise RuntimeError(self.fail)
        self._browser = object()
        self._is_authenticated = True


class ClientBrokerAuthTest(unittest.TestCase):
    """Chase and Wells Fargo keep one browser client that logs in once."""

    def test_already_authenticated_client_is_ready_without_reauth(self):
        client = _FakeBrowserClient()
        asyncio.run(client._ensure_authenticated())
        status, _ = asyncio.run(authenticate_broker("Chase", {"client": client}))
        self.assertEqual(status, "ready")
        self.assertEqual(client.logins, 1)

    def test_unauthenticated_client_is_authenticated(self):
        client = _FakeBrowserClient()
        status, _ = asyncio.run(authenticate_broker("WellsFargo", {"client": client}))
        self.assertEqual(status, "ready")
        self.assertEqual(client.logins, 1)

    def test_failure_is_reported_with_the_reason(self):
        client = _FakeBrowserClient(fail="captcha")
        status, message = asyncio.run(authenticate_broker("Chase", {"client": client}))
        self.assertEqual(status, "failed")
        self.assertIn("captcha", message)

    def test_progress_callback_fires_before_a_slow_login(self):
        seen = []
        asyncio.run(authenticate_broker("Chase", {"client": _FakeBrowserClient()}, progress=seen.append))
        self.assertTrue(any("Chase" in line for line in seen))


class SkippedBrokerTest(unittest.TestCase):
    def test_missing_session_is_skipped_not_failed(self):
        # An unconfigured broker is not a failure to report to the operator.
        self.assertEqual(asyncio.run(authenticate_broker("Chase", None))[0], "skipped")

    def test_non_dict_session_is_skipped(self):
        self.assertEqual(asyncio.run(authenticate_broker("Chase", "nonsense"))[0], "skipped")

    def test_client_broker_without_a_client_is_skipped(self):
        self.assertEqual(asyncio.run(authenticate_broker("Chase", {}))[0], "skipped")


class LoginRaisesTest(unittest.TestCase):
    def test_a_login_that_raises_fails_that_broker_with_the_reason(self):
        async def get_session(name):
            raise RuntimeError("login rejected")

        status, message = asyncio.run(log_in_and_authenticate("Chase", get_session))
        self.assertEqual(status, "failed")
        self.assertIn("login rejected", message)
