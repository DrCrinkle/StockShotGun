"""Per-broker decisions behind the TUI's "Auth Browsers" button.

This lived as a chain of `if broker_name == ...` branches inside a closure in
`run_tui`, where nothing could test it and the broker list was a literal in the
middle of the function. Fidelity shipped as the 14th broker and never reached
that list, so the button silently could not authenticate it. Extracted so the
decision for one broker is an ordinary function with tests (2026-08-30).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

# Brokers that need an interactive or out-of-band step before they can trade: a
# real browser login, or a token minted by a separate command. Everything else
# authenticates from environment credentials at session init.
#
# Still a literal rather than a registry-derived list, so broker 15 will drift
# the same way this one did. The durable fix is an `interactive_auth` flag on
# BrokerSpec; until then, this constant is at least under test.
BROWSER_AUTH_BROKERS = ("Chase", "WellsFargo", "SoFi", "Webull", "Fidelity")

READY = "ready"
FAILED = "failed"
SKIPPED = "skipped"

_FIDELITY_RELOGIN = "Fidelity session expired; run `./stockshotgun fidelity-login`"
_WEBULL_RETOKEN = (
    "Webull needs a verified trade token — run `./stockshotgun webull-token`"
)


async def authenticate_broker(
    broker_name: str,
    session: Any,
    *,
    progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, str]:
    """Bring one browser-based broker to a usable session.

    Returns ``(status, message)`` where status is one of:

    - ``"ready"``   -- the broker has a live session and can trade
    - ``"failed"``  -- it does not, and `message` says what the operator must do
    - ``"skipped"`` -- the broker is not configured; not a failure to report

    `progress` is called with a human-readable line immediately before any slow
    operation, so the caller can repaint before blocking. Never raises: an
    exception from a broker becomes a ``failed`` with its text, because one
    broker's dead browser must not abort the others.
    """
    if not session or not isinstance(session, dict):
        return (SKIPPED, "")

    if broker_name == "Webull":
        # The OpenAPI session is a signed key plus a verified trade token; there
        # is no client object and no in-app re-auth. Tokens are minted
        # out-of-band by `./stockshotgun webull-token`, which sends an SMS.
        if str(session.get("token") or "").strip():
            return (READY, "")
        return (FAILED, _WEBULL_RETOKEN)

    if broker_name == "Fidelity":
        # NEVER auto-login, and check this before the client branch below.
        # Fidelity's login answers an MFA challenge no headless browser can
        # satisfy, and a silent fall-through surfaces as an empty holdings list
        # -- which the post-split sweep reads as a state to act on. Probe the
        # cached session instead and hand back the one command that fixes it.
        from brokers.fidelity import fidelityValidate  # type: ignore[import-untyped]

        if progress:
            progress("Checking Fidelity session...")
        try:
            ok, reason = await fidelityValidate()
        except Exception as exc:
            return (FAILED, f"Fidelity auth check failed: {exc}")
        if ok is False:
            return (FAILED, reason or _FIDELITY_RELOGIN)
        return (READY, "")

    if broker_name == "SoFi":
        # Cookie-based: authenticating means driving the login and keeping the
        # jar. Unlike Fidelity this one can complete unattended, because the OTP
        # step is answered from SOFI_TOTP.
        from brokers.sofi import _sofi_get_cookies  # type: ignore[import-untyped]

        if progress:
            progress("Authenticating SoFi...")
        try:
            cookies = await _sofi_get_cookies(session)
        except Exception as exc:
            return (FAILED, f"SoFi auth failed: {exc}")
        return (READY, "") if cookies else (FAILED, "SoFi auth failed")

    client = session.get("client")
    if client is None:
        return (SKIPPED, "")

    if getattr(client, "_is_authenticated", False):
        return (READY, "")

    if progress:
        progress(f"Authenticating {broker_name}...")
    try:
        await client._ensure_authenticated()
    except Exception as exc:
        return (FAILED, f"{broker_name} auth failed: {exc}")
    return (READY, "")
