"""Consent-banner dismissal and click-interception probing.

Regression cover for the 2026-08-30 SoFi outage: OneTrust's consent banner
(`div#onetrust-policy`) sat on top of the Auth0 "Log in" button, so every
`trusted_click` landed on the banner and the login silently never started.
`_sofi_authenticate` clears cookies before a fresh login, which also drops
OneTrust's consent cookie, so the banner re-renders on exactly the path that
needs the button.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from brokers.browser_utils import (  # noqa: E402
    CONSENT_DISMISS_SELECTORS,
    describe_click_blocker,
    dismiss_consent_banner,
)


def run(coro):
    import asyncio

    return asyncio.run(coro)


class FakePage:
    """Minimal page double: canned `evaluate`, scripted `select`."""

    def __init__(self, evaluate_result=None, evaluate_error=None, elements=None):
        self._evaluate_result = evaluate_result
        self._evaluate_error = evaluate_error
        self._elements = elements or {}
        self.selected: list[str] = []

    async def evaluate(self, _script):
        if self._evaluate_error:
            raise self._evaluate_error
        return self._evaluate_result

    async def select(self, selector, timeout=None):
        self.selected.append(selector)
        found = self._elements.get(selector)
        if found is None:
            raise TimeoutError(f"no element for {selector}")
        return found


class FakeElement:
    def __init__(self, click_error=None):
        self.clicks = 0
        self._click_error = click_error

    async def click(self):
        self.clicks += 1
        if self._click_error:
            raise self._click_error


class DescribeClickBlockerTest(unittest.TestCase):
    def test_returns_none_when_button_is_hittable(self):
        page = FakePage(evaluate_result=json.dumps({"intercepted": False}))
        self.assertIsNone(run(describe_click_blocker(page, "form button")))

    def test_returns_blocker_when_intercepted(self):
        # Shape observed live on login.sofi.com, 2026-08-30.
        payload = {
            "intercepted": True,
            "blocker": {
                "tag": "DIV",
                "id": "onetrust-policy",
                "cls": "",
                "text": "We use pixels and other tracking technologies",
            },
        }
        page = FakePage(evaluate_result=json.dumps(payload))
        blocker = run(describe_click_blocker(page, "form button[type=submit]"))
        self.assertIsNotNone(blocker)
        assert blocker is not None
        self.assertEqual(blocker["id"], "onetrust-policy")

    def test_missing_element_is_not_reported_as_blocked(self):
        page = FakePage(evaluate_result=json.dumps({"missing": True}))
        self.assertIsNone(run(describe_click_blocker(page, "form button")))

    def test_probe_failure_fails_open(self):
        # A broken probe must never be the reason a working login is refused.
        page = FakePage(evaluate_error=RuntimeError("CDP detached"))
        self.assertIsNone(run(describe_click_blocker(page, "form button")))

    def test_malformed_json_fails_open(self):
        page = FakePage(evaluate_result="not json")
        self.assertIsNone(run(describe_click_blocker(page, "form button")))

    def test_empty_evaluate_result_fails_open(self):
        page = FakePage(evaluate_result=None)
        self.assertIsNone(run(describe_click_blocker(page, "form button")))

    def test_intercepted_without_blocker_detail_still_reports(self):
        page = FakePage(evaluate_result=json.dumps({"intercepted": True}))
        self.assertEqual(run(describe_click_blocker(page, "form button")), {})


class DismissConsentBannerTest(unittest.TestCase):
    def test_clicks_first_matching_selector_and_reports_it(self):
        button = FakeElement()
        page = FakePage(elements={"#onetrust-reject-all-handler": button})
        self.assertEqual(
            run(dismiss_consent_banner(page)), "#onetrust-reject-all-handler"
        )
        self.assertEqual(button.clicks, 1)

    def test_prefers_declining_over_accepting(self):
        # Both dismiss the banner; declining is the better default.
        self.assertEqual(CONSENT_DISMISS_SELECTORS[0], "#onetrust-reject-all-handler")
        self.assertIn("#onetrust-accept-btn-handler", CONSENT_DISMISS_SELECTORS)

    def test_falls_through_to_next_selector_when_first_is_absent(self):
        button = FakeElement()
        page = FakePage(elements={"#onetrust-accept-btn-handler": button})
        self.assertEqual(
            run(dismiss_consent_banner(page)), "#onetrust-accept-btn-handler"
        )
        self.assertEqual(button.clicks, 1)

    def test_returns_none_when_no_banner_present(self):
        page = FakePage(elements={})
        self.assertIsNone(run(dismiss_consent_banner(page)))

    def test_click_failure_falls_through_rather_than_raising(self):
        broken = FakeElement(click_error=RuntimeError("detached node"))
        working = FakeElement()
        page = FakePage(
            elements={
                "#onetrust-reject-all-handler": broken,
                "#onetrust-accept-btn-handler": working,
            }
        )
        self.assertEqual(
            run(dismiss_consent_banner(page)), "#onetrust-accept-btn-handler"
        )
        self.assertEqual(working.clicks, 1)

    def test_no_banner_is_not_an_error_for_callers(self):
        # The happy path on a warm jar: banner already consented away.
        page = FakePage(elements={})
        self.assertIsNone(run(dismiss_consent_banner(page, timeout=0)))


if __name__ == "__main__":
    unittest.main()


class AwaitTwofaInputTest(unittest.TestCase):
    """Auth0 routes the OTP step to a fresh document at /u/mfa-otp-challenge.

    The old 3s/2s `page.select` budget expired before that field resolved, so an
    ordinary OTP prompt fell through to the manual "second challenge" branch and
    blocked an otherwise unattended login (observed live 2026-08-30).
    """

    def setUp(self):
        from brokers.sofi import _await_twofa_input

        self.fn = _await_twofa_input

    def test_returns_handle_once_code_field_appears(self):
        element = FakeElement()
        page = ScriptedPage(
            [
                {"present": False, "url": "https://login.sofi.com/u/login"},
                {"present": False, "url": "https://login.sofi.com/u/mfa-otp-challenge"},
                {"present": True, "url": "https://login.sofi.com/u/mfa-otp-challenge"},
            ],
            elements={"input[id=code]": element},
        )
        self.assertIs(run(self.fn(page, timeout=3)), element)

    def test_returns_none_when_login_completed_without_mfa(self):
        # A remembered device skips OTP entirely; that is not a failure.
        page = ScriptedPage(
            [{"present": False, "url": "https://www.sofi.com/wealth/app/overview"}]
        )
        self.assertIsNone(run(self.fn(page, timeout=3)))

    def test_returns_none_when_field_never_appears(self):
        page = ScriptedPage(
            [{"present": False, "url": "https://login.sofi.com/u/id-challenge"}]
        )
        self.assertIsNone(run(self.fn(page, timeout=1)))

    def test_probe_errors_do_not_abort_the_wait(self):
        element = FakeElement()
        page = ScriptedPage(
            [
                RuntimeError("CDP detached"),
                {"present": True, "url": "https://login.sofi.com/u/mfa-otp-challenge"},
            ],
            elements={"input[id=code]": element},
        )
        self.assertIs(run(self.fn(page, timeout=3)), element)

    def test_missing_handle_after_probe_says_present_is_not_fatal(self):
        page = ScriptedPage(
            [{"present": True, "url": "https://login.sofi.com/u/mfa-otp-challenge"}],
            elements={},
        )
        self.assertIsNone(run(self.fn(page, timeout=2)))


class ScriptedPage:
    """Page double returning a queued sequence of `evaluate` payloads."""

    def __init__(self, script, elements=None):
        self._script = list(script)
        self._elements = elements or {}

    async def evaluate(self, _script):
        step = self._script[0] if len(self._script) == 1 else self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        return json.dumps(step)

    async def select(self, selector, timeout=None):
        found = self._elements.get(selector)
        if found is None:
            raise TimeoutError(f"no element for {selector}")
        return found


class TwofaAuthenticatedSignalTest(unittest.TestCase):
    """The OTP wait must not mistake the login page for a finished login.

    Auth0 serves the login from a URL whose `state` blob carries the
    /wealth/app redirect target, and the pre-login navigation target is
    /wealth/app itself, so a bare substring test returns None immediately and
    drops a real OTP page into the manual-challenge branch (2026-08-30).
    """

    def setUp(self):
        from brokers.sofi import _await_twofa_input

        self.fn = _await_twofa_input

    def test_login_url_mentioning_wealth_app_is_not_authenticated(self):
        element = FakeElement()
        page = ScriptedPage(
            [
                {
                    "present": False,
                    "url": "https://login.sofi.com/u/login?redirect=/wealth/app",
                },
                {
                    "present": True,
                    "url": "https://login.sofi.com/u/mfa-otp-challenge",
                },
            ],
            elements={"input[id=code]": element},
        )
        self.assertIs(run(self.fn(page, timeout=3)), element)

    def test_real_app_url_off_the_login_host_is_authenticated(self):
        page = ScriptedPage(
            [{"present": False, "url": "https://www.sofi.com/wealth/app/overview"}]
        )
        self.assertIsNone(run(self.fn(page, timeout=3)))


class FalsyElementTest(unittest.TestCase):
    """A zendriver Element wrapping an empty <input> is falsy.

    `_await_twofa_input` must hand that element back unchanged, and callers must
    test it with `is not None`. Truthiness discarded a real OTP field and sent an
    otherwise unattended login into the manual-challenge branch (2026-08-30).
    """

    def test_falsy_element_is_still_returned(self):
        from brokers.sofi import _await_twofa_input

        class FalsyElement:
            def __bool__(self):
                return False

        element = FalsyElement()
        page = ScriptedPage(
            [{"present": True, "url": "https://login.sofi.com/u/mfa-otp-challenge"}],
            elements={"input[id=code]": element},
        )
        result = run(_await_twofa_input(page, timeout=2))
        self.assertIs(result, element)
        self.assertIsNotNone(result)
        self.assertFalse(bool(result))
