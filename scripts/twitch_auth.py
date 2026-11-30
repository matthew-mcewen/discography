"""
One-time local helper for the broadcaster (or a moderator) of the Twitch
channel configured as `twitch.channel_login` in config.yaml.

Getting the bot's watch-streak tracking working requires a Twitch user
access token — from you, the broadcaster or a mod — with the `user:read:chat`
scope, so the bot can subscribe to that channel's chat notifications. This
script is NOT part of the running bot; run it by hand, once, whenever you
need a fresh token:

    python scripts/twitch_auth.py

It will:
  1. Read TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET from .env.
  2. Open your browser to Twitch's authorization page.
  3. Catch the redirect on a temporary local server (http://localhost:17563).
  4. Exchange the authorization code for a refresh token.
  5. Print the refresh token for you to paste into .env yourself, as
     TWITCH_CHAT_REFRESH_TOKEN. Nothing is written to disk automatically.

Your registered Twitch application (https://dev.twitch.tv/console/apps) must
list `http://localhost:17563` as an OAuth Redirect URL.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

from dotenv import load_dotenv

REDIRECT_PORT = 17563
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}"
SCOPE = "user:read:chat"

_captured_code: str | None = None


class _RedirectHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server's required method name)
        global _captured_code
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)

        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()

        if "code" in params:
            _captured_code = params["code"][0]
            self.wfile.write(b"<html><body>Authorized. You can close this tab.</body></html>")
        else:
            error = params.get("error_description", params.get("error", ["unknown error"]))[0]
            self.wfile.write(f"<html><body>Authorization failed: {error}</body></html>".encode())

    def log_message(self, format: str, *args) -> None:  # noqa: A002 (matches base signature)
        pass  # silence the default request logging


def _wait_for_code() -> str:
    server = HTTPServer(("localhost", REDIRECT_PORT), _RedirectHandler)
    print(f"Waiting for the Twitch redirect on {REDIRECT_URI} ...")
    while _captured_code is None:
        server.handle_request()
    server.server_close()
    return _captured_code


def _exchange_code(client_id: str, client_secret: str, code: str) -> dict:
    data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        }
    ).encode()
    req = urllib.request.Request("https://id.twitch.tv/oauth2/token", data=data, method="POST")
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)


def main() -> None:
    load_dotenv()
    client_id = os.environ.get("TWITCH_CLIENT_ID")
    client_secret = os.environ.get("TWITCH_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise SystemExit(
            "TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET must be set in .env before running this script."
        )

    authorize_url = "https://id.twitch.tv/oauth2/authorize?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
        }
    )
    print("Opening your browser to authorize as the broadcaster or a moderator of the channel...")
    print(f"If it doesn't open automatically, visit:\n  {authorize_url}\n")
    webbrowser.open(authorize_url)

    code = _wait_for_code()
    tokens = _exchange_code(client_id, client_secret, code)

    if "refresh_token" not in tokens:
        raise SystemExit(f"Token exchange failed: {tokens}")

    print("\nSuccess! Add this line to your .env file:\n")
    print(f"TWITCH_CHAT_REFRESH_TOKEN={tokens['refresh_token']}\n")


if __name__ == "__main__":
    main()
