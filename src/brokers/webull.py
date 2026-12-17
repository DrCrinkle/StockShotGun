"""Webull OpenAPI broker integration (official signed-key API).

It speaks the REST API directly over the shared ``http_client`` and takes no
dependency on Webull's own SDK, which claims the top-level ``webull`` package.

Auth is a two-part scheme, per login:

1. An App Key / App Secret pair signs every request (HMAC-SHA256).
2. A *trade token* (``x-access-token``) is required on top of the signature,
   even for read-only calls. It is created once, verified by the operator in
   the Webull mobile app, then reused. It carries an absolute 15-day expiry
   that ordinary API traffic does NOT extend; ``ensure_token`` renews it by
   calling the refresh endpoint once it is within a few days of lapsing.

Webull issues one key pair per approved account holder, so supporting more
than one Webull login means carrying more than one key pair, each with its own
independently verified trade token. Configure them as a JSON array in
``WEBULL_PROFILES``::

    [{"name": "main", "app_key": "us.xxxx", "app_secret": "yyyy"},
     {"name": "second", "app_key": "us.xxxx", "app_secret": "yyyy"}]

Per-profile ``region``, ``account_ids``, and ``trading_session`` keys override
the global defaults. A flat ``WEBULL_APP_KEY`` / ``WEBULL_APP_SECRET`` pair is
still honored and becomes a single implicit profile, so single-login setups
need no migration.

Signing is implemented from Webull's own SDK source rather than its published
docs: the docs advertise HMAC-SHA1 with an MD5 body digest, but the SDK
unconditionally overrides the signer to HMAC-SHA256 with a SHA256 body digest.
The docs are stale; the wire format below is what the server actually accepts.
"""

import settings
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from .base import format_qty, http_client, rate_limiter

BROKER_NAME = "Webull"

# Region -> trading API host. Market-data and event hosts are not used here.
_HOSTS = {
    "us": "api.webull.com",
    "hk": "api.webull.hk",
    "jp": "api.webull.co.jp",
}

_SIGN_ALGORITHM = "HMAC-SHA256"
_SIGN_VERSION = "1.0"
_API_VERSION = "v2"
_ISO_8601 = "%Y-%m-%dT%H:%M:%SZ"

# Webull expires an unverified token 5 minutes after creation.
_VERIFY_TIMEOUT_SECONDS = 300
_VERIFY_POLL_SECONDS = 5

# Refresh error codes that mean the token no longer exists server-side.
_DEAD_TOKEN_CODES = ("TOKEN_NOT_EXIST", "INVALID_TOKEN")

# Token create's answer once a login has failed verification too often.
_VERIFY_LOCKED_CODE = "VERIFY_FAILURE_EXCEED_LIMIT"


class WebullVerificationLocked(RuntimeError):
    """Webull refuses new tokens after repeated failed verifications.

    Terminal: every further create counts against the same limit, so nothing
    retries it. The operator waits, then runs one attended `webull-token`.
    """

_TOKEN_DIR = settings.TOKENS_DIR
_TRADING_SESSIONS = ("CORE", "ALL", "NIGHT")


def _default_region():
    return (os.getenv("WEBULL_API_REGION") or "us").strip().lower()


def _host_for(region):
    return _HOSTS.get((region or "us").strip().lower(), _HOSTS["us"])


def _split_csv(raw):
    return [token.strip() for token in str(raw or "").split(",") if token.strip()]


def _slug(name):
    """Filesystem-safe profile slug for the token filename."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(name or "default")).strip("_")
    return cleaned.lower() or "default"


def _normalize_session(value, profile_name=""):
    """Validate a configured trading session, warning and defaulting on junk."""
    session = (value or "ALL").strip().upper()
    if session not in _TRADING_SESSIONS:
        where = f" for profile {profile_name!r}" if profile_name else ""
        print(
            f"Unknown trading session {session!r}{where}; "
            f"expected one of {', '.join(_TRADING_SESSIONS)}. Falling back to ALL."
        )
        return "ALL"
    return session


def _profile_from_raw(raw, default_name):
    if not isinstance(raw, dict):
        return None
    app_key = str(raw.get("app_key") or raw.get("appKey") or "").strip()
    app_secret = str(raw.get("app_secret") or raw.get("appSecret") or "").strip()
    if not app_key or not app_secret:
        return None

    name = str(raw.get("name") or default_name).strip() or default_name
    account_ids = raw.get("account_ids")
    if account_ids is None:
        account_ids = raw.get("accountIds")
    if isinstance(account_ids, list):
        account_ids = [str(a).strip() for a in account_ids if str(a).strip()]
    else:
        account_ids = _split_csv(account_ids)

    return {
        "name": name,
        "app_key": app_key,
        "app_secret": app_secret,
        "region": str(raw.get("region") or _default_region()).strip().lower(),
        "account_ids": account_ids,
        "trading_session": _normalize_session(raw.get("trading_session"), name),
    }


def load_profiles():
    """Every configured Webull login, newest config shape first.

    ``WEBULL_PROFILES`` (a JSON array, or an object with a ``profiles`` key)
    wins when present. Otherwise the flat ``WEBULL_APP_KEY`` /
    ``WEBULL_APP_SECRET`` pair becomes one implicit profile so existing
    single-login setups keep working untouched.
    """
    raw_profiles = (os.getenv("WEBULL_PROFILES") or "").strip()
    if raw_profiles:
        try:
            parsed = json.loads(raw_profiles)
        except (TypeError, ValueError):
            print("WEBULL_PROFILES is not valid JSON; ignoring it")
            parsed = None

        if isinstance(parsed, dict):
            parsed = parsed.get("profiles")
        if isinstance(parsed, dict):
            parsed = [parsed]

        if isinstance(parsed, list):
            profiles = []
            seen = set()
            for index, entry in enumerate(parsed):
                profile = _profile_from_raw(entry, f"profile{index + 1}")
                if not profile:
                    continue
                # Names key the token file, so they must be unique.
                name = profile["name"]
                if name in seen:
                    name = f"{name}-{index + 1}"
                    profile["name"] = name
                seen.add(name)
                profiles.append(profile)
            if profiles:
                return profiles
            # The retired fork used this same env var with a completely
            # different shape (access_token/refresh_token/uuid). Say so, rather
            # than leaving the operator to guess why their profiles vanished.
            legacy = any(
                isinstance(entry, dict)
                and ("access_token" in entry or "refresh_token" in entry)
                for entry in parsed
            )
            if legacy:
                print(
                    "WEBULL_PROFILES is in the retired browser-extension format "
                    "(access_token/refresh_token). The OpenAPI needs app_key/"
                    "app_secret per profile; ignoring it. Remove the stale entry."
                )
            else:
                print("WEBULL_PROFILES contained no usable app_key/app_secret pairs")

    key = (os.getenv("WEBULL_APP_KEY") or "").strip()
    secret = (os.getenv("WEBULL_APP_SECRET") or "").strip()
    if not key or not secret:
        return []

    return [
        {
            "name": "default",
            "app_key": key,
            "app_secret": secret,
            "region": _default_region(),
            "account_ids": _split_csv(os.getenv("WEBULL_API_ACCOUNT_IDS")),
            "trading_session": _normalize_session(os.getenv("WEBULL_TRADING_SESSION")),
        }
    ]


def _trading_session(is_limit_order, profile):
    """Which sessions an order may route into.

    ``CORE`` is regular hours only, ``ALL`` includes extended hours, ``NIGHT``
    is night trading only. Defaults to ``ALL`` so post-split sells are not
    stranded by a closed regular session.

    Webull only accepts a non-CORE session on a LIMIT order: previewing a
    market order with ``ALL`` or ``NIGHT`` is rejected outright with
    ``OPENAPI_PARAM_ERR`` (verified against both a listed and an OTC symbol).
    A market order is therefore pinned back to ``CORE`` rather than being sent
    in a shape the server is guaranteed to refuse. Pass a limit price to
    actually reach extended hours.
    """
    value = _normalize_session(profile.get("trading_session"))
    if not is_limit_order and value != "CORE":
        return "CORE"
    return value


def _nonce():
    name = socket.gethostname() + str(uuid.uuid1())
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _sign(uri, *, profile, query=None, body=None, access_token=None):
    """Build signed headers (and the exact body string that was signed).

    The body must be transmitted byte-for-byte as signed, so the serialized
    string is returned alongside the headers rather than re-serialized later.
    """
    app_key = profile["app_key"]
    app_secret = profile["app_secret"]

    headers = {
        "x-app-key": app_key,
        "x-timestamp": datetime.now(timezone.utc).strftime(_ISO_8601),
        "x-signature-version": _SIGN_VERSION,
        "x-signature-algorithm": _SIGN_ALGORITHM,
        "x-signature-nonce": _nonce(),
    }

    # Signed params are the lowercased signing headers plus host and query.
    sign_params = {k.lower(): v for k, v in headers.items()}
    sign_params["host"] = _host_for(profile.get("region"))
    for key, value in (query or {}).items():
        existing = sign_params.get(key)
        sign_params[key] = str(value) if existing is None else f"{existing}&{value}"

    raw_body = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    string_to_sign = uri + "&" + "&".join(
        f"{k}={v}" for k, v in sorted(sign_params.items())
    )
    if raw_body is not None:
        string_to_sign += "&" + hashlib.sha256(raw_body.encode()).hexdigest().upper()

    signature = base64.b64encode(
        hmac.new(
            (app_secret + "&").encode(),
            quote(string_to_sign, safe="").encode(),
            hashlib.sha256,
        ).digest()
    ).decode()

    headers["x-signature"] = signature
    headers["x-version"] = _API_VERSION
    if access_token:
        headers["x-access-token"] = access_token
    if raw_body is not None:
        headers["Content-Type"] = "application/json"
    return headers, raw_body


async def _request(
    method,
    uri,
    *,
    profile,
    query=None,
    body=None,
    access_token=None,
    extra_headers=None,
):
    """Signed request against the trading host. Returns the httpx response."""
    await rate_limiter.wait_if_needed(BROKER_NAME)
    headers, raw_body = _sign(
        uri, query=query, body=body, access_token=access_token, profile=profile
    )
    if extra_headers:
        headers.update(extra_headers)

    host = _host_for(profile.get("region"))
    url = f"https://{host}{uri}"
    if method == "GET":
        return await http_client.get(url, params=query or None, headers=headers)
    return await http_client.post(url, content=raw_body, headers=headers)


def _token_path(profile):
    return _TOKEN_DIR / f"webull_openapi_{_slug(profile['name'])}.json"


def _legacy_token_path():
    """Pre-multi-profile token location, adopted once by the first profile."""
    return _TOKEN_DIR / "webull_openapi.json"


def _load_token(profile):
    path = _token_path(profile)
    if not path.exists():
        legacy = _legacy_token_path()
        # A single-login install predating profiles keeps its verified token
        # instead of forcing a fresh SMS round-trip.
        if profile["name"] == "default" and legacy.exists():
            path = legacy
        else:
            return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as e:
        print(f"Could not read Webull token file {path}: {e}")
        return None
    if not isinstance(data, dict) or not data.get("token"):
        return None
    return data


def _save_token(profile, data):
    path = _token_path(profile)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.chmod(path, 0o600)
    except OSError as e:
        print(f"Could not persist Webull token for {profile['name']}: {e}")


async def _create_token(profile, existing_token=None):
    body = {"token": existing_token} if existing_token else {}
    response = await _request(
        "POST", "/openapi/auth/token/create", body=body, profile=profile
    )
    if response.status_code != 200:
        try:
            code = (response.json() or {}).get("error_code")
        except (ValueError, AttributeError):
            code = None
        if code == _VERIFY_LOCKED_CODE:
            raise WebullVerificationLocked(
                f"Webull has locked token verification for {profile['name']} "
                f"after repeated failed verifications ({_VERIFY_LOCKED_CODE}). "
                "Stop every StockShotGun run that uses Webull, wait for the lock "
                "to clear, then run `./stockshotgun webull-token` once, with the "
                "Webull app open to approve it."
            )
        print(
            f"Webull token create failed for {profile['name']} "
            f"(HTTP {response.status_code}): {response.text[:200]}"
        )
        return None
    try:
        return response.json()
    except ValueError:
        print(f"Webull token create returned non-JSON: {response.text[:200]}")
        return None


def _token_expiry(data):
    """Parse a token's absolute expiry into an aware datetime, or None.

    Webull reports milliseconds since epoch; seconds are tolerated in case the
    field ever changes shape, since guessing wrong by 1000x would either renew
    constantly or never renew at all.
    """
    raw = (data or {}).get("expires")
    if raw in (None, ""):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None

    for divisor in (1000.0, 1.0):
        try:
            moment = datetime.fromtimestamp(value / divisor, timezone.utc)
        except (OverflowError, OSError, ValueError):
            continue
        if 2000 < moment.year < 2100:
            return moment
    return None


def _refresh_threshold_days():
    raw = os.getenv("WEBULL_TOKEN_REFRESH_DAYS") or "3"
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        print(f"Invalid WEBULL_TOKEN_REFRESH_DAYS {raw!r}; using 3")
        return 3.0


def _token_expired(data):
    """True when the token's absolute expiry has already passed.

    Webull rejects a lapsed token (``INVALID_TOKEN``) even though the cached
    file still says ``NORMAL``, so the cached status alone is not proof.
    """
    expiry = _token_expiry(data)
    return expiry is not None and expiry <= datetime.now(timezone.utc)


def _needs_refresh(data):
    """True when a verified token is close enough to expiry to renew early."""
    expiry = _token_expiry(data)
    if expiry is None:
        return False
    remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
    return remaining <= _refresh_threshold_days() * 86400


async def _refresh_token(profile, token):
    response = await _request(
        "POST", "/openapi/auth/token/refresh", body={"token": token}, profile=profile
    )
    if response.status_code != 200:
        print(
            f"Webull token refresh failed for {profile['name']} "
            f"(HTTP {response.status_code}): {response.text[:200]}"
        )
    try:
        payload = response.json()
    except ValueError:
        print(f"Webull token refresh returned non-JSON: {response.text[:200]}")
        return None
    if response.status_code != 200:
        # Only the error code is passed on: it says whether the token is dead.
        return {"error_code": payload.get("error_code")} if isinstance(payload, dict) else None
    return payload


async def _try_refresh(profile, cached):
    """Renew a near-expiry token, keeping the old one on any doubt.

    Returns None only when the token is proven dead: past its expiry, or
    refused by Webull as not existing (``TOKEN_NOT_EXIST``/``INVALID_TOKEN``).
    A cached ``NORMAL`` status is not proof of life; the Aug 2026 token
    stayed ``NORMAL`` on disk for three months after it lapsed.

    Verified live: this endpoint *extends* the existing token rather than
    issuing a new one -- the token string comes back unchanged with its expiry
    pushed to 15 days from now, so the window is rolling, not fixed at mint.
    (Webull's adjacent OAuth and market-data flows do rotate and invalidate;
    the trade token does not.) The write still only happens on an
    unambiguously verified response, so a malformed or PENDING reply leaves
    the working token untouched instead of stranding the session.
    """
    refreshed = await _refresh_token(profile, cached["token"])
    if refreshed and refreshed.get("error_code") in _DEAD_TOKEN_CODES:
        print(
            f"Webull no longer knows the token for {profile['name']} "
            f"({refreshed['error_code']}); a new one must be verified."
        )
        return None
    if not refreshed or not refreshed.get("token"):
        return _keep_unless_expired(profile, cached, "refresh did not return a token")

    if refreshed.get("status") != "NORMAL":
        return _keep_unless_expired(
            profile, cached, f"refresh returned status {refreshed.get('status')!r}"
        )

    _save_token(profile, refreshed)
    expiry = _token_expiry(refreshed)
    when = expiry.date().isoformat() if expiry else "unknown"
    print(f"✓ Refreshed Webull token for {profile['name']} (now expires {when})")
    return refreshed["token"]


def _keep_unless_expired(profile, cached, why):
    """The cached token when it is still inside its expiry, else None.

    A token already past its expiry is dead whatever its cached status says,
    so it is not kept.
    """
    if _token_expired(cached):
        when = _token_expiry(cached)
        print(
            f"Webull token for {profile['name']} expired on "
            f"{when.date().isoformat() if when else 'an unknown date'} and could "
            f"not be renewed ({why})."
        )
        return None
    print(f"Keeping existing Webull token for {profile['name']} ({why})")
    return cached["token"]


async def _check_token(profile, token):
    response = await _request(
        "POST", "/openapi/auth/token/check", body={"token": token}, profile=profile
    )
    if response.status_code != 200:
        return None
    try:
        return response.json()
    except ValueError:
        return None


async def _adopt_verified(profile, cached):
    """The unattended path: a cached token verified since it was minted, or None.

    It never creates a token. Creating one texts the operator, and every
    unverified one counts toward Webull's verification limit
    (``VERIFY_FAILURE_EXCEED_LIMIT``), so only `webull-token` creates.
    """
    if cached and cached.get("token"):
        checked = await _check_token(profile, cached["token"])
        if checked and checked.get("status") == "NORMAL":
            _save_token(profile, checked)
            return checked["token"]
    print(
        f"Webull profile {profile['name']!r} has no verified token; "
        "run `./stockshotgun webull-token`."
    )
    return None


async def ensure_token(profile, interactive=True):
    """Return a verified trade token for one profile, minting one if needed.

    A cached NORMAL token is returned as-is (renewed when near expiry).
    Otherwise, only when ``interactive``, a new token is created, which sends
    an SMS to the phone on that Webull login; the operator confirms it in the
    app under Menu -> Messages -> OpenAPI Notifications. Polls until verified
    or the 5-minute server-side window expires. Raises
    ``WebullVerificationLocked`` when Webull refuses new tokens.
    """
    cached = _load_token(profile)
    if cached and cached.get("status") == "NORMAL":
        # Renew before the 15-day expiry rather than after, so a lapse never
        # costs an SMS round-trip mid-sweep.
        if not _needs_refresh(cached):
            return cached["token"]
        token = await _try_refresh(profile, cached)
        if token:
            return token
        # The cached token is dead: never reuse it.
        cached = None

    if not interactive:
        return await _adopt_verified(profile, cached)

    created = await _create_token(profile, cached.get("token") if cached else None)
    if not created or not created.get("token"):
        return None

    if created.get("status") == "NORMAL":
        _save_token(profile, created)
        return created["token"]

    print(
        f"\nWebull sent a verification code by SMS for profile "
        f"{profile['name']!r}.\n"
        "Open the Webull app -> Menu -> Messages -> OpenAPI Notifications and "
        "enter it.\nWaiting for verification (expires in 5 minutes)..."
    )

    deadline = time.monotonic() + _VERIFY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(_VERIFY_POLL_SECONDS)
        checked = await _check_token(profile, created["token"])
        if checked and checked.get("status") == "NORMAL":
            _save_token(profile, checked)
            print(f"✓ Webull token verified for {profile['name']}")
            return checked["token"]

    print(
        f"✗ Webull token for {profile['name']} was not verified in time; "
        "re-run to try again."
    )
    return None


async def ensure_all_tokens(interactive=True):
    """Mint/verify a token for every configured profile. Returns per-profile ok."""
    results = {}
    for profile in load_profiles():
        token = await ensure_token(profile, interactive=interactive)
        results[profile["name"]] = bool(token)
    return results


async def _fetch_accounts(profile, token):
    """Return a list of account IDs for one profile, or None on failure."""
    response = await _request(
        "GET",
        "/openapi/account/list",
        query={},
        access_token=token,
        profile=profile,
    )
    if response.status_code != 200:
        print(
            f"Error listing Webull accounts for {profile['name']} "
            f"(HTTP {response.status_code}): {response.text[:200]}"
        )
        return None

    try:
        payload = response.json()
    except ValueError:
        print(f"Unexpected Webull account response: {response.text[:200]}")
        return None

    # The endpoint has shipped both a bare list and a wrapped object.
    records = (
        payload
        if isinstance(payload, list)
        else payload.get("data") or payload.get("accounts")
    )
    if not isinstance(records, list):
        print(f"Unexpected Webull account payload shape: {str(payload)[:200]}")
        return None

    account_ids = []
    for record in records:
        if isinstance(record, dict):
            account_id = record.get("account_id") or record.get("accountId")
            if account_id:
                account_ids.append(str(account_id))
        elif record:
            account_ids.append(str(record))

    return account_ids


async def _login_profile(profile):
    """One login's session entry; raises when it cannot be used."""
    token = await ensure_token(profile, interactive=False)
    if not token:
        raise RuntimeError("no verified token (run `./stockshotgun webull-token`)")
    accounts = await _fetch_accounts(profile, token)
    if accounts is None:
        raise RuntimeError("account list could not be read")
    allowlist = profile.get("account_ids") or []
    if allowlist:
        accounts = [a for a in accounts if a in allowlist]
    return {"name": profile["name"], "token": token, "account_ids": accounts, "profile": profile}


async def get_webull_session():
    """Log in every configured Webull login and list its accounts.

    Raises when no login can be used. A login that fails while another works
    is recorded under ``"failed"``: trades still go to the working logins, but
    a holdings read raises, because the failed login's accounts are unread.
    """
    profiles = load_profiles()
    if not profiles:
        raise RuntimeError(
            "no usable Webull app_key/app_secret pair (WEBULL_PROFILES, or "
            "WEBULL_APP_KEY/WEBULL_APP_SECRET)"
        )
    ready = []
    failed = {}
    for profile in profiles:
        try:
            ready.append(await _login_profile(profile))
        except Exception as e:
            failed[profile["name"]] = str(e)
            print(f"✗ Webull profile {profile['name']}: {e}")

    if not ready:
        reasons = "; ".join(f"{name}: {why}" for name, why in failed.items())
        raise RuntimeError(f"no Webull login could be used ({reasons})")
    total_accounts = sum(len(p["account_ids"]) for p in ready)
    plural = "s" if total_accounts != 1 else ""
    profile_note = f" across {len(ready)} profiles" if len(ready) > 1 else ""
    print(f"✓ Webull OpenAPI initialized ({total_accounts} account{plural}{profile_note})")
    return {
        "profiles": ready,
        "failed": failed,
        "token": ready[0]["token"],
        "account_ids": [account for p in ready for account in p["account_ids"]],
    }


def _holdings_key(entry, account_id, multi_profile):
    """Key holdings by account, disambiguated by profile when there are many.

    The CLI and TUI renderers already split a ``profile:account`` key, so a
    multi-login setup shows which login an account belongs to without any
    renderer change.
    """
    if multi_profile:
        return f"{entry['name']}:{account_id}"
    return account_id


def _parse_position(position, ticker=None):
    """Normalize one Webull OpenAPI position record."""
    if not isinstance(position, dict):
        return None

    symbol = position.get("symbol") or position.get("ticker")
    if not symbol:
        return None
    if ticker and str(symbol).upper() != str(ticker).upper():
        return None

    def _number(*keys):
        for key in keys:
            value = position.get(key)
            if value in (None, ""):
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return 0.0

    return {
        "symbol": str(symbol).upper(),
        "quantity": _number("quantity", "position", "qty"),
        "price": _number("last_price", "lastPrice", "market_price"),
        # Webull reports both directly, so pass them through rather than
        # letting the renderer re-derive value as price * quantity.
        "cost_basis": _number("cost", "cost_price"),
        "current_value": _number("market_value", "marketValue"),
    }


async def webullGetHoldings(session, ticker=None):
    """Get holdings across every configured Webull login."""

    failed = session.get("failed") or {}
    if failed:
        raise RuntimeError(
            "Webull logins could not be read: "
            + "; ".join(f"{name}: {why}" for name, why in failed.items())
        )
    entries = session["profiles"]
    if not entries:
        raise RuntimeError("No Webull accounts found.")
    multi_profile = len(entries) > 1

    holdings_data = {}
    for entry in entries:
        for account_id in entry.get("account_ids", []):
            response = await _request(
                "GET",
                "/openapi/assets/positions",
                query={"account_id": account_id},
                access_token=entry["token"],
                profile=entry["profile"],
            )
            if response.status_code != 200:
                raise RuntimeError(
                    f"Webull positions for {account_id}: HTTP "
                    f"{response.status_code}: {response.text[:200]}"
                )
            try:
                payload = response.json()
            except ValueError as e:
                raise RuntimeError(
                    f"Webull positions for {account_id} are not JSON: {response.text[:200]}"
                ) from e

            if isinstance(payload, list):
                records = payload
            elif isinstance(payload, dict):
                records = payload.get("positions") or payload.get("data") or []
            else:
                records = []

            parsed = [p for p in (_parse_position(r, ticker) for r in records) if p]
            holdings_data[_holdings_key(entry, account_id, multi_profile)] = parsed

    return holdings_data


def _build_order(side, qty, ticker, price, profile):
    """Build one ``new_orders`` entry for a simple US equity order."""
    order = {
        "client_order_id": uuid.uuid4().hex,
        "combo_type": "NORMAL",
        "instrument_type": "EQUITY",
        "entrust_type": "QTY",
        "support_trading_session": _trading_session(bool(price), profile),
        "symbol": str(ticker).upper(),
        "market": "US",
        "side": str(side).upper(),
        "order_type": "LIMIT" if price else "MARKET",
        "time_in_force": "DAY",
        "quantity": format_qty(qty),
    }
    if price:
        order["limit_price"] = str(price)
    return order


async def webullValidate(session, side, qty, ticker, price):
    """Pre-flight a ticker via the order preview endpoint on the first login."""

    entries = session["profiles"]
    entry = next((e for e in entries if e.get("account_ids")), None)
    if not entry:
        return (None, "")

    profile = entry["profile"]
    body = {
        "account_id": entry["account_ids"][0],
        "new_orders": [_build_order(side, qty, ticker, price, profile)],
    }
    response = await _request(
        "POST",
        "/openapi/trade/order/preview",
        body=body,
        access_token=entry["token"],
        extra_headers={"category": "US_EQUITY"},
        profile=profile,
    )
    if response.status_code != 200:
        return (False, f"Preview failed (HTTP {response.status_code})")

    payload = response.json()
    if isinstance(payload, dict) and payload.get("error_code"):
        return (False, str(payload.get("message") or payload["error_code"]))
    return (True, "")


async def webullTrade(session, side, qty, ticker, price):
    """Execute a trade on every account of every configured Webull login."""

    entries = session["profiles"]
    if not any(entry.get("account_ids") for entry in entries):
        print("No Webull accounts found.")
        return False

    multi_profile = len(entries) > 1
    success_count = 0
    for entry in entries:
        profile = entry["profile"]
        label = f"{entry['name']}:" if multi_profile else ""
        for account_id in entry.get("account_ids", []):
            try:
                body = {
                    "account_id": account_id,
                    "new_orders": [_build_order(side, qty, ticker, price, profile)],
                }
                response = await _request(
                    "POST",
                    "/openapi/trade/order/place",
                    body=body,
                    access_token=entry["token"],
                    extra_headers={"category": "US_EQUITY"},
                    profile=profile,
                )

                if response.status_code != 200:
                    print(
                        f"Error placing Webull order on {label}{account_id} "
                        f"(HTTP {response.status_code}): {response.text[:200]}"
                    )
                    continue

                payload = response.json()
                if isinstance(payload, dict) and payload.get("error_code"):
                    print(
                        f"Webull rejected order on {label}{account_id}: "
                        f"{payload.get('message') or payload['error_code']}"
                    )
                    continue

                action = "Bought" if str(side).lower() == "buy" else "Sold"
                print(
                    f"{action} {format_qty(qty)} {ticker} on Webull "
                    f"account {label}{account_id}"
                )
                success_count += 1
            except Exception as e:
                print(
                    f"Error trading {ticker} on Webull account "
                    f"{label}{account_id}: {e}"
                )

    return success_count > 0


async def webullAuthenticate(session, progress=None):
    """Ready once a verified trade token exists. There is no in-app re-auth:
    tokens are minted out-of-band by `./stockshotgun webull-token` (SMS)."""
    if str(session.get("token") or "").strip():
        return True, ""
    return False, "Webull needs a verified trade token — run `./stockshotgun webull-token`"


async def webullHealth(mock: bool = False):
    """Readiness beyond credentials: signed keys + verified tokens + accounts.

    Returns ``(ready, details, lines)``: whether Webull can trade, the details
    the health JSON carries, and the human summary lines.
    """
    import contextlib
    import io

    from .session_manager import session_manager

    profiles = load_profiles()
    details: dict[str, Any] = {
        "profiles_configured": len(profiles),
        "profiles_token_ready": 0,
        "token_status": "missing",
        "accounts_discovered": 0,
        "init_error": "",
    }

    if profiles:
        statuses = []
        for profile in profiles:
            cached_token = _load_token(profile)
            status = str(cached_token.get("status") or "unknown") if cached_token else "missing"
            if status == "NORMAL" and _token_expired(cached_token):
                status = "EXPIRED"
            statuses.append(f"{profile['name']}={status}")
            if status == "NORMAL":
                details["profiles_token_ready"] += 1
        details["token_status"] = (
            statuses[0].split("=", 1)[1] if len(statuses) == 1 else ", ".join(statuses)
        )
        if not mock:
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    webull_session = await session_manager.get_session(BROKER_NAME)
                if webull_session:
                    details["accounts_discovered"] = len(webull_session.get("account_ids") or [])
                else:
                    details["init_error"] = (
                        "Webull session not initialized (run `./stockshotgun webull-token`)"
                    )
            except Exception as exc:
                details["init_error"] = str(exc)
    else:
        details["init_error"] = (
            "No Webull credentials configured "
            "(WEBULL_PROFILES, or WEBULL_APP_KEY/WEBULL_APP_SECRET)"
        )

    ready = details["profiles_token_ready"] > 0 and details["accounts_discovered"] > 0
    lines = [
        f"logins configured: {details['profiles_configured']}, "
        f"token-verified: {details['profiles_token_ready']}",
        f"trade token: {details['token_status']}",
        f"accounts discovered: {details['accounts_discovered']}",
    ]
    if details["init_error"]:
        lines.append(f"init error: {details['init_error']}")
    return ready, details, lines
