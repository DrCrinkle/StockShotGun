"""TastyTrade's guided credential setup: the OAuth authorization-code flow.

`./stockshotgun setup` runs this in place of prompting for each credential
(registry: ``BrokerSpec.setup``). It is kept apart from ``tastytrade.py`` so
trading never imports a local HTTP server.
"""

import os
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from tastytrade import Session

TASTYTRADE_OAUTH_APP_URL = (
    "https://my.tastytrade.com/app.html#/manage/api-access/oauth-applications"
)
TASTYTRADE_AUTH_URL = "https://my.tastytrade.com/auth.html"
TASTYTRADE_TOKEN_URL = "https://api.tastyworks.com/oauth/token"
TASTYTRADE_REDIRECT_URI = "http://localhost:8000"
TASTYTRADE_SCOPES = "read trade"


class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    """HTTP handler that captures the OAuth authorization code from the callback."""

    auth_code = None
    auth_error = None

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if "error" in params:
            _OAuthCallbackHandler.auth_error = params["error"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h2>Authorization failed.</h2>"
                b"<p>You can close this tab.</p></body></html>"
            )
        elif "code" in params:
            _OAuthCallbackHandler.auth_code = params["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h2>Authorization successful!</h2>"
                b"<p>You can close this tab and return to the terminal.</p></body></html>"
            )
        else:
            self.send_response(400)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h2>Missing code parameter.</h2></body></html>"
            )

    def log_message(self, format, *args):
        pass  # Suppress request logging


def _exchange_code_for_tokens(client_id, client_secret, code):
    """Exchange an authorization code for access + refresh tokens.

    Returns:
        dict with 'access_token', 'refresh_token', 'expires_in' on success.
    Raises:
        Exception on failure.
    """
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": TASTYTRADE_REDIRECT_URI,
    }

    resp = httpx.post(
        TASTYTRADE_TOKEN_URL,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )

    if resp.status_code != 200:
        raise Exception(f"Token exchange failed ({resp.status_code}): {resp.text}")

    return resp.json()


def setup_tastytrade():
    """Guided OAuth setup for TastyTrade.

    Runs the full OAuth authorization code flow:
    1. User provides client_id and client_secret from their TastyTrade OAuth app
    2. Opens browser to TastyTrade authorization page
    3. Starts a local server to capture the callback with the authorization code
    4. Exchanges the code for tokens
    5. Validates by creating a Session

    Returns:
        True if credentials were set, False if skipped.
    """
    print(f"{'-' * 10}TastyTrade OAuth Setup{'-' * 10}")
    print()

    existing_secret = os.getenv("TASTY_CLIENT_SECRET")
    existing_token = os.getenv("TASTY_REFRESH_TOKEN")
    if existing_secret and existing_token:
        print("Existing TastyTrade credentials found.")
        keep = input("Keep existing credentials? (Y/n): ").strip().lower()
        if keep != "n":
            return True

    print("Step 1: Create an OAuth application on TastyTrade (if you haven't already)")
    print(f"  URL: {TASTYTRADE_OAUTH_APP_URL}")
    print("  - Select scopes: 'read' and 'trade'")
    print(f"  - Set callback URL to: {TASTYTRADE_REDIRECT_URI}")
    print("  - Click Create and save both the Client ID and Client Secret")
    print()

    open_browser = (
        input("Open TastyTrade OAuth apps page in browser? (Y/n): ").strip().lower()
    )
    if open_browser != "n":
        webbrowser.open(TASTYTRADE_OAUTH_APP_URL)

    print()
    print("Step 2: Enter your app credentials")
    print()

    client_id = input("TastyTrade Client ID (or ENTER to skip): ").strip()
    if not client_id:
        print("Skipping TastyTrade setup.")
        return False

    client_secret = input("TastyTrade Client Secret (or ENTER to skip): ").strip()
    if not client_secret:
        print("Skipping TastyTrade setup.")
        return False

    print()
    print("Step 3: Authorize the app")
    print("  A browser window will open for you to log in and authorize.")
    print("  After authorizing, you'll be redirected back here automatically.")
    print()

    state = secrets.token_urlsafe(32)
    auth_params = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": TASTYTRADE_REDIRECT_URI,
            "scope": TASTYTRADE_SCOPES,
            "state": state,
        }
    )
    auth_url = f"{TASTYTRADE_AUTH_URL}?{auth_params}"

    _OAuthCallbackHandler.auth_code = None
    _OAuthCallbackHandler.auth_error = None

    server = HTTPServer(("localhost", 8000), _OAuthCallbackHandler)

    # Run server in background thread so we can wait for the callback
    server_thread = threading.Thread(target=server.handle_request, daemon=True)
    server_thread.start()

    print("Opening browser for authorization...")
    webbrowser.open(auth_url)
    print("Waiting for authorization callback...")

    server_thread.join(timeout=300)
    server.server_close()

    if _OAuthCallbackHandler.auth_error:
        print(f"Authorization error: {_OAuthCallbackHandler.auth_error}")
        return False

    if not _OAuthCallbackHandler.auth_code:
        print("Timed out waiting for authorization. Please try again.")
        return False

    code = _OAuthCallbackHandler.auth_code
    print("Authorization code received!")

    print("Exchanging authorization code for tokens...")
    try:
        token_data = _exchange_code_for_tokens(client_id, client_secret, code)
    except Exception as e:
        print(f"Token exchange failed: {e}")
        return False

    refresh_token = token_data.get("refresh_token")
    if not refresh_token:
        print(f"No refresh token in response: {token_data}")
        return False

    print("Tokens received!")

    print("Validating credentials...")
    try:
        Session(client_secret, refresh_token)
        print("TastyTrade credentials validated successfully!")
    except Exception as e:
        print(f"Warning: Validation failed ({e}), saving credentials anyway.")

    os.environ["TASTY_CLIENT_ID"] = client_id
    os.environ["TASTY_CLIENT_SECRET"] = client_secret
    os.environ["TASTY_REFRESH_TOKEN"] = refresh_token
    return True
