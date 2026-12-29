"""Credential-shaped keys never leave the process (ISA ISC-16).

Applied to every broker holdings payload, whichever surface asked, and to
every logged tool call.
"""

from __future__ import annotations

from typing import Any

CREDENTIAL_KEY_STEMS = (
    "password",
    "_secret",
    "oauth_token",
    "refresh_token",
    "access_token",
    "session_cookie",
    "session_id",
    "api_key",
    "bearer_token",
    "mfa_code",
    "otp_code",
    "cookie",
)


def is_credential_key(key: Any) -> bool:
    lowered = str(key).lower()
    return any(stem in lowered for stem in CREDENTIAL_KEY_STEMS)


def strip_credentials(payload: Any) -> Any:
    """Drop credential-shaped keys at any depth of dicts and lists."""
    if isinstance(payload, dict):
        return {k: strip_credentials(v) for k, v in payload.items() if not is_credential_key(k)}
    if isinstance(payload, list):
        return [strip_credentials(item) for item in payload]
    return payload
