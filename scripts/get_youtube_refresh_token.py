"""One-time OAuth consent flow to mint YOUTUBE_OAUTH_REFRESH_TOKEN for
app/youtube_upload.py. Run this yourself, locally, in your own terminal —
not through an AI agent's tool calls — since it needs your own browser
login to the Google account that owns the YouTube channel, and its
output should never pass through a shared chat transcript.

Usage:
    set YT_CLIENT_ID=your-client-id                (Windows cmd)
    $env:YT_CLIENT_ID = "your-client-id"           (PowerShell)
    export YT_CLIENT_ID=your-client-id             (bash)
    ... same for YT_CLIENT_SECRET ...
    python scripts/get_youtube_refresh_token.py

Prints a URL to open in a browser (log in as the channel owner, click
Allow), then catches the redirect on a local port and exchanges the
code for tokens. Writes ONLY the refresh_token to a file in your home
directory — never printed to the terminal, so it can't leak into a
screen-shared session or a copy-pasted terminal log by accident. Open
that file yourself, copy the value into Railway's
YOUTUBE_OAUTH_REFRESH_TOKEN, then delete the file.
"""

import http.server
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

REDIRECT_PORT = 8765
REDIRECT_URI = f"http://localhost:{REDIRECT_PORT}/oauth2callback"
SCOPE = "https://www.googleapis.com/auth/youtube.upload"
TOKEN_URL = "https://oauth2.googleapis.com/token"
OUT_FILE = os.path.join(os.path.expanduser("~"), "youtube_refresh_token.txt")


def main() -> None:
    client_id = os.environ.get("YT_CLIENT_ID")
    client_secret = os.environ.get("YT_CLIENT_SECRET")
    if not client_id or not client_secret:
        print("Set YT_CLIENT_ID and YT_CLIENT_SECRET as environment variables first.")
        sys.exit(1)

    auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "prompt": "consent",  # forces a fresh refresh_token even after a prior grant
        }
    )

    received: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            if "code" in params:
                received["code"] = params["code"][0]
                self.wfile.write(
                    b"<html><body>Success. Close this tab and check your terminal.</body></html>"
                )
            else:
                self.wfile.write(b"<html><body>No code received.</body></html>")

        def log_message(self, *args):
            pass  # quiet — don't clutter the terminal with HTTP log lines

    print(f"Open this URL, logged in as the YouTube channel's Google account:\n\n{auth_url}\n")
    print("Waiting for you to approve...")

    server = http.server.HTTPServer(("localhost", REDIRECT_PORT), Handler)
    server.handle_request()  # blocks for exactly one request, then returns

    code = received.get("code")
    if not code:
        print("No authorization code received — did the browser show an error?")
        sys.exit(1)

    body = urllib.parse.urlencode(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        }
    ).encode()
    req = urllib.request.Request(TOKEN_URL, data=body)
    try:
        with urllib.request.urlopen(req) as resp:
            tokens = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        print(f"Google rejected the token exchange (HTTP {e.code}): {e.read().decode()}")
        print("Double-check YT_CLIENT_ID and YT_CLIENT_SECRET are correct and try again.")
        sys.exit(1)

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        print(
            "No refresh_token in the response. If you've authorized this exact "
            "OAuth client before, revoke it at https://myaccount.google.com/permissions "
            "and try again — Google only issues a refresh_token on first consent "
            "unless the old grant is revoked first."
        )
        sys.exit(1)

    with open(OUT_FILE, "w") as f:
        f.write(refresh_token)

    print(f"\nDone. Refresh token written to: {OUT_FILE}")
    print("Open that file yourself, copy the value into Railway's YOUTUBE_OAUTH_REFRESH_TOKEN,")
    print("then delete the file.")


if __name__ == "__main__":
    main()
