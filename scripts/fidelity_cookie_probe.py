#!/usr/bin/env python3
"""Throwaway probe: does a saved cookie jar survive Fidelity's device check?

This answers ONE question before anyone writes a FidelityClient: can we log in
once by hand and then reach the positions page headless off a pickled cookie
jar, the way `src/brokers/wellsfargo.py` does? If yes, Fidelity needs no new
plumbing in `browser_utils` and `user_data_dir` profiles stay unbuilt.

    # 1. headed. A browser opens; log in yourself, MFA and all. Saves the jar.
    PYTHONPATH=src HEADLESS=false python scripts/fidelity_cookie_probe.py login

    # 2. headless. Loads the jar and reports whether it landed authenticated.
    PYTHONPATH=src python scripts/fidelity_cookie_probe.py check

Exit codes: 0 authenticated, 1 not authenticated, 2 probe error.
Delete this file once the question is settled.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from brokers.browser_utils import (
    create_browser,
    get_page_title,
    get_page_url,
    navigate_and_wait,
    poll_for_condition,
    stop_browser,
)

LOGIN_URL = "https://digital.fidelity.com/prgw/digital/login/full-page"
POSITIONS_URL = "https://digital.fidelity.com/ftgw/digital/portfolio/positions"

COOKIES_PATH = Path("tokens/fidelity_cookies.pkl")

# Fidelity bounces an unauthenticated request into /prgw/ (observed live:
# /prgw/digital/signin/retail). Everything logged-in sits under /ftgw/.
_LOGIN_PATH_MARKERS = ("/prgw/", "/login", "/signin")

# Match on the URL PATH only, never the whole URL. The bounce carries the
# original destination in a query string
# (?AuthRedUrl=https://digital.fidelity.com/ftgw/digital/portfolio/positions),
# so a substring test against the full URL reports a logged-out redirect as a
# success. An empty-jar run did exactly that before this was split out.
_POSITIONS_PATH = "/portfolio/positions"


async def is_authenticated(page) -> bool:
    """True when the browser is sitting on a real, logged-in positions page."""
    path = urlsplit(await get_page_url(page)).path.lower()
    if any(marker in path for marker in _LOGIN_PATH_MARKERS):
        return False
    return _POSITIONS_PATH in path


async def describe(page) -> str:
    return f"url={await get_page_url(page)!r} title={await get_page_title(page)!r}"


async def run_login(timeout: int) -> int:
    """Open the login page headed, wait for a human, then save the jar."""
    COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)

    browser = await create_browser(headless=False)
    try:
        page = await browser.get(LOGIN_URL)
        print(f"Browser open at {LOGIN_URL}")
        print(f"Log in (MFA included). Waiting up to {timeout}s for the positions page.")

        # Nudge to positions once credentials are in, then watch for the landing.
        async def landed() -> bool:
            if await is_authenticated(page):
                return True
            path = urlsplit(await get_page_url(page)).path.lower()
            if not any(m in path for m in _LOGIN_PATH_MARKERS):
                await navigate_and_wait(page, POSITIONS_URL)
            return await is_authenticated(page)

        if not await poll_for_condition(landed, timeout=timeout, interval=3):
            print(f"FAIL: never reached the positions page. {await describe(page)}")
            return 1

        await browser.cookies.save(str(COOKIES_PATH))
        os.chmod(COOKIES_PATH, 0o600)
        print(f"OK: authenticated, jar saved to {COOKIES_PATH} (mode 600).")
        print("Now run the headless check.")
        return 0
    finally:
        await stop_browser(browser)


async def run_check(headless: bool) -> int:
    """Load the jar into a fresh browser and see whether it is still trusted."""
    if not COOKIES_PATH.exists():
        print(f"FAIL: {COOKIES_PATH} does not exist. Run `login` first.")
        return 2

    browser = await create_browser(headless=headless)
    try:
        await browser.cookies.load(str(COOKIES_PATH))
        page = await browser.get(POSITIONS_URL)
        await navigate_and_wait(page, POSITIONS_URL)

        if await is_authenticated(page):
            print(f"PASS: cookie jar survived. {await describe(page)}")
            print("Verdict: Fidelity can reuse the Wells Fargo cookie pattern.")
            return 0

        print(f"FAIL: bounced to login. {await describe(page)}")
        print("Verdict: cookies alone are not enough; try a persistent user_data_dir.")
        return 1
    finally:
        await stop_browser(browser)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)

    login = sub.add_parser("login", help="headed one-time login; saves the cookie jar")
    login.add_argument(
        "--timeout", type=int, default=300, help="seconds to wait for you (default 300)"
    )

    check = sub.add_parser("check", help="load the jar and report authentication")
    check.add_argument(
        "--headed", action="store_true", help="run the check visibly instead of headless"
    )

    args = parser.parse_args()
    if args.action == "login":
        return asyncio.run(run_login(args.timeout))
    return asyncio.run(run_check(headless=not args.headed))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("interrupted")
        sys.exit(2)
