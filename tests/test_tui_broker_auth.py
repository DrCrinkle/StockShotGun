"""The TUI's "Auth Browsers" button: which brokers need an interactive or
out-of-band step, and what each broker's authenticate hook reports."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from brokers.browser_utils import BrowserBrokerClient  # noqa: E402
from tui.broker_auth import (  # noqa: E402
    interactive_auth_brokers,
    authenticate_broker,
)


def run(coro):
    import asyncio

    return asyncio.run(coro)


class BrowserBrokerListTest(unittest.TestCase):
    def test_every_broker_needing_interactive_auth_is_listed(self):
        for name in ("Chase", "WellsFargo", "SoFi", "Webull", "Fidelity"):
            self.assertIn(name, interactive_auth_brokers())

    def test_api_only_brokers_are_not_listed(self):
        for name in ("Robinhood", "Tradier", "Public", "Schwab"):
            self.assertNotIn(name, interactive_auth_brokers())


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
            status, message = run(authenticate_broker("Fidelity", {"session": object()}))
        self.assertEqual(status, "ready")

    def test_expired_session_fails_with_the_relogin_command(self):
        reason = "Fidelity session expired; run ./stockshotgun fidelity-login"
        with mock.patch(
            "brokers.fidelity.fidelityValidate",
            new=mock.AsyncMock(return_value=(False, reason)),
        ):
            status, message = run(authenticate_broker("Fidelity", {"session": object()}))
        self.assertEqual(status, "failed")
        self.assertIn("fidelity-login", message)

    def test_never_calls_an_automated_login(self):
        validate = mock.AsyncMock(return_value=(False, "expired"))
        client = mock.Mock()
        client._ensure_authenticated = mock.AsyncMock()
        with mock.patch("brokers.fidelity.fidelityValidate", new=validate):
            run(authenticate_broker("Fidelity", {"session": object(), "client": client}))
        client._ensure_authenticated.assert_not_awaited()

    def test_validate_raising_is_reported_not_propagated(self):
        with mock.patch(
            "brokers.fidelity.fidelityValidate",
            new=mock.AsyncMock(side_effect=RuntimeError("cookie jar unreadable")),
        ):
            status, message = run(authenticate_broker("Fidelity", {"session": object()}))
        self.assertEqual(status, "failed")
        self.assertIn("cookie jar unreadable", message)


class WebullAuthTest(unittest.TestCase):
    def test_verified_token_is_ready(self):
        status, _ = run(authenticate_broker("Webull", {"token": "abc123"}))
        self.assertEqual(status, "ready")

    def test_missing_token_points_at_the_mint_command(self):
        status, message = run(authenticate_broker("Webull", {"token": "   "}))
        self.assertEqual(status, "failed")
        self.assertIn("webull-token", message)


class SofiAuthTest(unittest.TestCase):
    def test_cookies_returned_is_ready(self):
        with mock.patch(
            "brokers.sofi._sofi_get_cookies",
            new=mock.AsyncMock(return_value={"SOFI_SESSION": "x"}),
        ):
            status, _ = run(authenticate_broker("SoFi", {"username": "u"}))
        self.assertEqual(status, "ready")

    def test_no_cookies_is_failed(self):
        with mock.patch(
            "brokers.sofi._sofi_get_cookies", new=mock.AsyncMock(return_value=None)
        ):
            status, _ = run(authenticate_broker("SoFi", {"username": "u"}))
        self.assertEqual(status, "failed")

    def test_exception_is_reported_not_propagated(self):
        with mock.patch(
            "brokers.sofi._sofi_get_cookies",
            new=mock.AsyncMock(side_effect=RuntimeError("browser died")),
        ):
            status, message = run(authenticate_broker("SoFi", {"username": "u"}))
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
        run(client._ensure_authenticated())
        status, _ = run(authenticate_broker("Chase", {"client": client}))
        self.assertEqual(status, "ready")
        self.assertEqual(client.logins, 1)

    def test_unauthenticated_client_is_authenticated(self):
        client = _FakeBrowserClient()
        status, _ = run(authenticate_broker("WellsFargo", {"client": client}))
        self.assertEqual(status, "ready")
        self.assertEqual(client.logins, 1)

    def test_failure_is_reported_with_the_reason(self):
        client = _FakeBrowserClient(fail="captcha")
        status, message = run(authenticate_broker("Chase", {"client": client}))
        self.assertEqual(status, "failed")
        self.assertIn("captcha", message)

    def test_progress_callback_fires_before_a_slow_login(self):
        seen = []
        run(authenticate_broker("Chase", {"client": _FakeBrowserClient()}, progress=seen.append))
        self.assertTrue(any("Chase" in line for line in seen))


class SkippedBrokerTest(unittest.TestCase):
    def test_missing_session_is_skipped_not_failed(self):
        # An unconfigured broker is not a failure to report to the operator.
        self.assertEqual(run(authenticate_broker("Chase", None))[0], "skipped")

    def test_non_dict_session_is_skipped(self):
        self.assertEqual(run(authenticate_broker("Chase", "nonsense"))[0], "skipped")

    def test_client_broker_without_a_client_is_skipped(self):
        self.assertEqual(run(authenticate_broker("Chase", {}))[0], "skipped")
