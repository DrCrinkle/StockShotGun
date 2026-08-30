"""Per-broker decisions behind the TUI's "Auth Browsers" button.

This logic used to live in a closure inside `run_tui` with no test coverage,
which is how Fidelity stayed missing from the browser-broker list for months
after it shipped. The decision for one broker is now a module-level function so
it can be exercised without standing up urwid.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tui.broker_auth import (  # noqa: E402
    BROWSER_AUTH_BROKERS,
    authenticate_broker,
)


def run(coro):
    import asyncio

    return asyncio.run(coro)


class BrowserBrokerListTest(unittest.TestCase):
    def test_every_broker_needing_interactive_auth_is_listed(self):
        for name in ("Chase", "WellsFargo", "SoFi", "Webull", "Fidelity"):
            self.assertIn(name, BROWSER_AUTH_BROKERS)

    def test_api_only_brokers_are_not_listed(self):
        for name in ("Robinhood", "Tradier", "Public", "Schwab"):
            self.assertNotIn(name, BROWSER_AUTH_BROKERS)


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


class ClientBrokerAuthTest(unittest.TestCase):
    """Chase and Wells Fargo keep a client object that can re-authenticate."""

    def test_already_authenticated_client_is_ready_without_reauth(self):
        client = mock.Mock()
        client._is_authenticated = True
        client._ensure_authenticated = mock.AsyncMock()
        status, _ = run(authenticate_broker("Chase", {"client": client}))
        self.assertEqual(status, "ready")
        client._ensure_authenticated.assert_not_awaited()

    def test_unauthenticated_client_is_authenticated(self):
        client = mock.Mock()
        client._is_authenticated = False
        client._ensure_authenticated = mock.AsyncMock()
        status, _ = run(authenticate_broker("WellsFargo", {"client": client}))
        self.assertEqual(status, "ready")
        client._ensure_authenticated.assert_awaited_once()

    def test_failure_is_reported_with_the_reason(self):
        client = mock.Mock()
        client._is_authenticated = False
        client._ensure_authenticated = mock.AsyncMock(side_effect=RuntimeError("captcha"))
        status, message = run(authenticate_broker("Chase", {"client": client}))
        self.assertEqual(status, "failed")
        self.assertIn("captcha", message)

    def test_progress_callback_fires_before_a_slow_login(self):
        seen = []
        client = mock.Mock()
        client._is_authenticated = False
        client._ensure_authenticated = mock.AsyncMock()
        run(authenticate_broker("Chase", {"client": client}, progress=seen.append))
        self.assertTrue(any("Chase" in line for line in seen))


class SkippedBrokerTest(unittest.TestCase):
    def test_missing_session_is_skipped_not_failed(self):
        # An unconfigured broker is not a failure to report to the operator.
        self.assertEqual(run(authenticate_broker("Chase", None))[0], "skipped")

    def test_non_dict_session_is_skipped(self):
        self.assertEqual(run(authenticate_broker("Chase", "nonsense"))[0], "skipped")

    def test_client_broker_without_a_client_is_skipped(self):
        self.assertEqual(run(authenticate_broker("Chase", {}))[0], "skipped")


if __name__ == "__main__":
    unittest.main()


class TuiUsesTheSharedListTest(unittest.TestCase):
    """Guard against the list drifting back inline.

    The original failure was not a wrong list, it was a list nothing could see:
    a literal inside `run_tui` that no test read and no registry fed.
    """

    def setUp(self):
        self.source = (
            Path(__file__).resolve().parents[1] / "src" / "tui" / "app.py"
        ).read_text()

    def test_app_imports_the_shared_constant(self):
        self.assertIn("BROWSER_AUTH_BROKERS", self.source)

    def test_app_carries_no_inline_browser_broker_list(self):
        self.assertNotIn("all_browser_brokers", self.source)
        self.assertNotIn('"Chase", "WellsFargo", "SoFi", "Webull"', self.source)

    def test_app_does_not_reimplement_the_per_broker_branches(self):
        # These belong in broker_auth.py now; back in app.py means drift.
        self.assertNotIn("_sofi_get_cookies", self.source)
        self.assertNotIn("_ensure_authenticated", self.source)
