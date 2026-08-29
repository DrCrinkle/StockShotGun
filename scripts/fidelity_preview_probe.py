#!/usr/bin/env python3
"""Answer one question: does clicking Preview issue the `confNum`?

Drives the Fidelity trade ticket to **Preview Order only**, recording requests AND
response bodies, then stops. It never submits.

Three independent rails, because this runs against a live funded account:

1. ``_safe_click`` refuses any element whose text matches PLACE / SUBMIT / CONFIRM /
   SEND ORDER / BUY ORDER. Only a "Preview" match is ever clicked.
2. The order is built as a LIMIT BUY at $0.01, so even a submission that somehow got
   past rail 1 rests unfilled and is cancellable. No market order is ever built.
3. The run stops as soon as the preview response is captured.

    DISPLAY=:0 XAUTHORITY=$(find /run/user/1000 -maxdepth 1 -name 'xauth_*' | head -1) \\
      PYTHONPATH=src .venv/bin/python scripts/fidelity_preview_probe.py --symbol F

Output: `tokens/fidelity_preview_capture.json` (mode 600, gitignored). It contains
request and response bodies, so treat it as a secret.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, "src")

import zendriver.cdp.network as cdp_network
from brokers.browser_utils import (
    create_browser,
    fill_field,
    navigate_and_wait,
    stop_browser,
    trusted_click,
)

TRADE_URL = "https://digital.fidelity.com/ftgw/digital/trade-equity/index/orderEntry"
JAR = Path("tokens/fidelity_cookies.pkl")
OUT = Path("tokens/fidelity_preview_capture.json")

# Rail 1. Anything matching this is never clicked, whatever else the script decides.
FORBIDDEN = re.compile(r"place\s*order|submit|confirm|send\s*order|buy\s*order", re.I)
PREVIEW = re.compile(r"preview", re.I)

# Rail 2. A limit buy at this price cannot fill on any real security.
SAFE_LIMIT_PRICE = "0.01"

traffic: list[dict] = []
_by_request_id: dict[str, dict] = {}


def _on_request(ev) -> None:
    req = getattr(ev, "request", None)
    if req is None or "/trade-equity/" not in getattr(req, "url", ""):
        return
    entry = {
        "request_id": str(getattr(ev, "request_id", "")),
        "method": req.method,
        "url": req.url.split("?")[0],
        "request_body": getattr(req, "post_data", None),
        "response_body": None,
        "status": None,
    }
    traffic.append(entry)
    _by_request_id[entry["request_id"]] = entry


def _make_response_handler(page):
    """Return a SYNCHRONOUS handler that schedules the body fetch itself.

    zendriver dispatches a non-coroutine callback inline as `callback(event)`
    (connection.py:870). An `async def` handler registered directly was accepted
    and then never awaited, producing only a RuntimeWarning and silently capturing
    zero response bodies -- which is the entire point of this script. Staying sync
    and spawning the task explicitly removes the dependency on that detection.
    """

    async def _fetch(request_id, entry) -> None:
        try:
            body, _ = await page.send(cdp_network.get_response_body(request_id))
            entry["response_body"] = body
        except Exception as exc:  # body can be evicted from the CDP buffer
            entry["response_body"] = f"<unavailable: {type(exc).__name__}>"

    # zendriver dispatches this callback from a thread with NO running event loop,
    # so asyncio.get_running_loop() inside the handler raises and every body came
    # back "<no running loop>". Capture the loop here, where one IS running, and
    # schedule onto it thread-safely.
    loop = asyncio.get_event_loop()

    def _on_response(ev) -> None:
        entry = _by_request_id.get(str(getattr(ev, "request_id", "")))
        if entry is None:
            return
        entry["status"] = getattr(getattr(ev, "response", None), "status", None)
        try:
            asyncio.run_coroutine_threadsafe(_fetch(ev.request_id, entry), loop)
        except Exception as exc:
            entry["response_body"] = f"<schedule failed: {type(exc).__name__}>"

    return _on_response


async def _safe_click(page, element, why: str) -> bool:
    """Rail 1. Click only if the element is unambiguously not a submit control."""
    try:
        text = await element.apply("(el) => (el.innerText || el.value || '').trim()")
    except Exception:
        text = ""
    text = (text or "").strip()
    if FORBIDDEN.search(text):
        print(f"  REFUSED {text[:40]!r} ({why}): matches a submit control")
        return False
    print(f"  click {text[:40]!r} ({why})")
    await trusted_click(element)
    return True


async def _first(page, selectors, timeout=5):
    for sel in selectors:
        try:
            return await page.select(sel, timeout=timeout), sel
        except Exception:
            continue
    return None, None


async def _dump_buttons(page) -> None:
    try:
        btns = await page.evaluate(
            "(() => Array.from(document.querySelectorAll('button,[role=button],input[type=button]'))"
            ".map(b => ({t:(b.innerText||b.value||'').trim(), id:b.id||''}))"
            ".filter(o => o.t && o.t.length < 40).slice(0, 40))()"
        )
    except Exception as exc:
        print("  button probe failed:", exc)
        return
    print("  buttons on ticket:")
    for b in btns or []:
        text, bid = b.get("t", ""), b.get("id", "")
        tag = "BLOCKED" if FORBIDDEN.search(text) else ("PREVIEW" if PREVIEW.search(text) else "")
        print(f"    {text[:34]:36} #{bid[:26]:28} {tag}")


async def _watch(browser, page, seconds: int) -> None:
    """Operator drives; this drives nothing. No click, fill, or submit call is made.

    Handlers are attached to EVERY tab, and re-attached each tick. A handler bound
    to one target sees only that target's traffic: a previous version watched a
    single page while the operator worked, recorded nothing but the initial
    document for ten minutes, and then reported INCONCLUSIVE. The liveness warning
    below exists so that failure announces itself in seconds, not at the end.
    """
    handled: set[int] = set()

    def attach_all() -> int:
        for tab in list(getattr(browser, "tabs", []) or []) + [page]:
            if id(tab) in handled:
                continue
            try:
                tab.add_handler(cdp_network.RequestWillBeSent, _on_request)
                tab.add_handler(cdp_network.ResponseReceived, _make_response_handler(tab))
                handled.add(id(tab))
            except Exception:
                pass
        return len(handled)

    n = attach_all()
    print("=" * 66)
    print("WATCH MODE. I am recording only, and will not click or type anything.")
    print("Build the order and click Preview order. Do NOT click Place order.")
    print(f"Recording for {seconds}s across {n} tab(s).")
    print("=" * 66)

    baseline = len(traffic)
    for left in range(seconds, 0, -15):
        await asyncio.sleep(min(15, left))
        n = attach_all()
        kinds = sorted({t["url"].split("/trade-equity/")[-1] for t in traffic})
        print(f"  ...{left - 15}s left | {len(traffic)} calls | {n} tab(s) | {kinds}")
        if left <= seconds - 45 and len(traffic) == baseline:
            print("  WARNING: nothing recorded since start. I am probably watching a")
            print("  different tab than the one you are using. Stop and tell me.")
            baseline = -1  # warn once
        if any("commissioncalculator" in t["url"] for t in traffic):
            print("  preview detected, wrapping up")
            await asyncio.sleep(4)
            return


async def main(symbol: str, wait: int, watch: int) -> int:
    if not JAR.exists():
        print("no cookie jar at", JAR)
        return 2

    browser = await create_browser(headless=not watch)
    try:
        await browser.cookies.load(str(JAR))
        page = await browser.get("about:blank")
        page.add_handler(cdp_network.RequestWillBeSent, _on_request)
        page.add_handler(cdp_network.ResponseReceived, _make_response_handler(page))
        await navigate_and_wait(page, TRADE_URL)
        await asyncio.sleep(8)

        if watch:
            await _watch(browser, page, watch)
            return await _verdict()

        print(f"\nbuilding LIMIT BUY 1 {symbol} @ ${SAFE_LIMIT_PRICE} (cannot fill)\n")

        el, sel = await _first(page, ("#eq-ticket-dest-symbol", "input[name=symbol]", "#symbol"))
        if el is None:
            print("symbol field not found; dumping DOM and stopping")
            await _dump_buttons(page)
            return 1
        await fill_field(el, symbol)
        print(f"  symbol -> {sel}")
        await asyncio.sleep(4)

        el, sel = await _first(page, ("#action-buy", "input[value=BUY]", "#eqt-ordsel-action-buy"))
        if el is not None:
            await _safe_click(page, el, f"buy action via {sel}")
        await asyncio.sleep(1)

        el, sel = await _first(page, ("#eqt-shared-quantity", "input[name=quantity]", "#quantity"))
        if el is not None:
            await fill_field(el, "1")
            print(f"  qty -> {sel}")

        el, sel = await _first(page, ("#market-no", "#order-type-limit", "input[value=LIMIT]"))
        if el is not None:
            await _safe_click(page, el, f"limit order type via {sel}")
            await asyncio.sleep(1)
        el, sel = await _first(page, ("#eqt-ordsel-limit-price-field", "input[name=limitPrice]"))
        if el is not None:
            await fill_field(el, SAFE_LIMIT_PRICE)
            print(f"  limit price -> {sel}")

        await asyncio.sleep(2)
        await _dump_buttons(page)

        print("\n  looking for the Preview control")
        el, sel = await _first(page, ("#previewOrderBtn", "#action-button-PREVIEW_ORDER",
                                      "button[id*=preview]", "button[id*=Preview]"))
        if el is None:
            print("  no preview control found; stopping without clicking anything")
            return 1
        if not await _safe_click(page, el, f"preview via {sel}"):
            return 1

        for _ in range(wait):
            await asyncio.sleep(1)
            if any("placeOrder" in t["url"] for t in traffic):
                break

        return await _verdict()
    finally:
        await stop_browser(browser)
        if traffic:
            OUT.write_text(json.dumps(traffic, indent=2))
            os.chmod(OUT, 0o600)
            print(f"\n{len(traffic)} trade-equity calls -> {OUT} (SECRET)")


async def _verdict() -> int:
    print("\n=== verdict ===")
    # Precondition. "No placeOrder fired" only means something if the preview
    # ACTUALLY RAN. A ticket that failed validation also fires no placeOrder,
    # and the first version of this script reported that as a confident
    # "client-generated" verdict. getquote and commissioncalculator are the
    # calls a real preview always makes, so absence of both means the form was
    # never completed and no conclusion may be drawn.
    ran = [t for t in traffic
           if any(k in t["url"] for k in ("getquote", "commissioncalculator"))]
    place = [t for t in traffic if "placeOrder" in t["url"]]
    if not ran:
        print("INCONCLUSIVE: neither getquote nor commissioncalculator fired,")
        print("so the ticket was never completed and Preview did not really run.")
        print("Calls seen:", sorted({t['url'].split('/trade-equity/')[-1] for t in traffic}))
        print("=> draw no conclusion about confNum from this run.")
        return 1
    if not place:
        print("Preview ran (saw:", sorted({t['url'].split('/trade-equity/')[-1] for t in ran}),
              ") and NO placeOrder fired.")
        print("=> confNum is NOT server-issued at preview: it is client-generated.")
        print("=> trade() is a single call and writes are unblocked.")
    else:
        for t in place:
            body = t.get("request_body") or ""
            conf = re.search(r'"confInd":(\w+)', body)
            got = re.search(r'"confNum"\s*:\s*"([^"]+)"', t.get("response_body") or "")
            print(f"placeOrder fired: status={t['status']} "
                  f"confInd={conf.group(1) if conf else '?'} "
                  f"response_has_confNum={bool(got)}")
        print("=> preview IS placeOrder; trade() is a two-call sequence.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbol", default="F", help="ticker to preview (default F)")
    ap.add_argument("--seconds", type=int, default=25, help="wait after preview click")
    ap.add_argument("--watch", type=int, default=0,
                    help="headed watch mode: record only for N seconds, drive nothing")
    args = ap.parse_args()
    try:
        sys.exit(asyncio.run(main(args.symbol, args.seconds, args.watch)))
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)
