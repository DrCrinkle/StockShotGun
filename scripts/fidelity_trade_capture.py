#!/usr/bin/env python3
"""Operator-driven capture of Fidelity's trade endpoints.

Opens a headed browser already authenticated from `tokens/fidelity_cookies.pkl`,
then records every XHR/fetch to a Fidelity host while YOU drive the trade ticket.
The script never clicks anything and never submits an order. It only watches.

    DISPLAY=:0 XAUTHORITY=$(find /run/user/1000 -maxdepth 1 -name 'xauth_*' | head -1) \
      PYTHONPATH=src HEADLESS=false .venv/bin/python scripts/fidelity_trade_capture.py --seconds 420

Output goes to `tokens/fidelity_trade_capture.json` (mode 600, gitignored). It holds
raw request bodies, so treat it as a secret and delete it once the endpoints are
transcribed into the spec. The console summary is redacted.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, "src")

import zendriver.cdp.network as cdp_network
from brokers.browser_utils import create_browser, navigate_and_wait, stop_browser

TRADE_URL = "https://digital.fidelity.com/ftgw/digital/trade-equity/index/orderEntry"
JAR = Path("tokens/fidelity_cookies.pkl")
OUT = Path("tokens/fidelity_trade_capture.json")

# Third-party telemetry that would bury the signal.
NOISE = ("datadoghq", "launchdarkly", "segment", "pendo", "cookielaw", "google",
         "adobe", "demdex", "omtrdc", "qualtrics", "newrelic", "tealium",
         "clarity", "facebook", "doubleclick", "scorecardresearch", "glassbox")

# Path fragments that look like an order lifecycle, used only to rank the summary.
INTERESTING = ("order", "trade", "preview", "verify", "validat", "submit",
               "quote", "eligib", "cash", "balance")

captured: list[dict] = []


def _record(ev) -> None:
    req = getattr(ev, "request", None)
    if req is None:  # RequestWillBeSentExtraInfo and friends carry no .request
        return
    rtype = str(getattr(ev, "type_", "") or "").split(".")[-1]
    url = req.url
    if "fidelity.com" not in url or any(n in url.lower() for n in NOISE):
        return
    captured.append({
        "type": rtype,
        "method": req.method,
        "url": url,
        "headers": dict(req.headers or {}),
        "body": getattr(req, "post_data", None),
    })


def _redact(value, keep: int = 8) -> str:
    text = str(value)
    return text if len(text) <= keep else f"{text[:keep]}...<{len(text)} chars>"


def _summarise() -> None:
    seen: set[tuple[str, str]] = set()
    unique = []
    for call in captured:
        key = (call["method"], call["url"].split("?")[0])
        if key in seen:
            continue
        seen.add(key)
        unique.append(call)

    ranked = sorted(
        unique,
        key=lambda c: (not any(i in c["url"].lower() for i in INTERESTING), c["url"]),
    )
    print(f"\n{len(captured)} Fidelity XHR/fetch calls, {len(unique)} unique endpoints.")
    print("Ranked, order-lifecycle-looking first. Bodies and tokens are redacted here.\n")
    for call in ranked:
        path = call["url"].split("fidelity.com", 1)[-1].split("?")[0]
        flag = "*" if any(i in call["url"].lower() for i in INTERESTING) else " "
        print(f"{flag} {call['method']:5} [{call.get('type','?'):9}] {path[:84]}")
        custom = sorted(
            k.lower() for k in call["headers"]
            if k.lower() not in ("accept", "accept-encoding", "accept-language",
                                 "referer", "user-agent", "content-type", "origin",
                                 "cookie", "traceparent", "tracestate")
        )
        if custom:
            print(f"        headers: {custom}")
        if call["body"]:
            print(f"        body:    {_redact(call['body'], 90)}")


async def main(seconds: int) -> int:
    if not JAR.exists():
        print(f"No cookie jar at {JAR}. Run the login probe first.")
        return 2

    browser = await create_browser(headless=False)
    try:
        await browser.cookies.load(str(JAR))
        page = await browser.get("about:blank")
        handled: set[int] = set()

        def _attach_all() -> None:
            for tab in list(getattr(browser, "tabs", []) or []) + [page]:
                if id(tab) in handled:
                    continue
                try:
                    tab.add_handler(cdp_network.RequestWillBeSent, _record)
                    handled.add(id(tab))
                except Exception:
                    pass

        _attach_all()
        await navigate_and_wait(page, TRADE_URL)
        _attach_all()

        print("=" * 68)
        print("Trade ticket open. I am only watching; I will not click or submit.")
        print(f"Recording for {seconds}s. Ctrl-C here stops early and still writes.")
        print("=" * 68)

        for remaining in range(seconds, 0, -15):
            await asyncio.sleep(min(15, remaining))
            _attach_all()  # pick up tabs opened mid-flow
            print(f"  ...{remaining - 15}s left, {len(captured)} calls, "
                  f"{len(handled)} tab(s) watched")
        return 0
    finally:
        await stop_browser(browser)
        if captured:
            OUT.write_text(json.dumps(captured, indent=2))
            os.chmod(OUT, 0o600)
            _summarise()
            print(f"\nRaw capture (SECRET, contains bodies): {OUT}")
        else:
            print("Nothing captured.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=int, default=420,
                        help="how long to record (default 420)")
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(main(args.seconds)))
    except KeyboardInterrupt:
        print("\nstopped early")
        sys.exit(0)
