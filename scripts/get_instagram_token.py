"""One-time helper to get INSTAGRAM_ACCESS_TOKEN and
INSTAGRAM_BUSINESS_ACCOUNT_ID for app/instagram.py. Run this yourself,
locally, in your own terminal — not through an AI agent's tool calls —
since it never should route a live token through a shared chat
transcript.

Prerequisite (do this first, in Meta's Graph API Explorer at
developers.facebook.com/tools/explorer):
  1. Select your Meta app in the top-right dropdown.
  2. Get a User Token with these permissions: instagram_business_content_publish,
     pages_show_list, pages_read_engagement, business_management.
  3. Copy that token — it's short-lived (about an hour), which is fine,
     this script immediately exchanges it for a long-lived one (~60 days).

Usage:
    $env:FB_APP_ID = "..."
    $env:FB_APP_SECRET = "..."
    $env:FB_SHORT_LIVED_TOKEN = "..."          (from the Explorer, above)
    python scripts/get_instagram_token.py

Writes ONLY the long-lived access token + the Instagram Business Account
ID to a file in your home directory — never printed to the terminal.
Open that file yourself, copy both values into Railway
(INSTAGRAM_ACCESS_TOKEN, INSTAGRAM_BUSINESS_ACCOUNT_ID), then delete it.

Note: a long-lived token expires after ~60 days. Re-run this script
(you'll need a fresh short-lived token from the Explorer again) to
refresh it — there's no automatic renewal built into the app.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

GRAPH_API_BASE = "https://graph.facebook.com/v25.0"
OUT_FILE = os.path.join(os.path.expanduser("~"), "instagram_credentials.txt")


def _get(path: str, params: dict) -> dict:
    url = f"{GRAPH_API_BASE}/{path}?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        print(f"Graph API call to {path} failed (HTTP {e.code}): {e.read().decode()}")
        sys.exit(1)


def main() -> None:
    app_id = os.environ.get("FB_APP_ID")
    app_secret = os.environ.get("FB_APP_SECRET")
    short_token = os.environ.get("FB_SHORT_LIVED_TOKEN")
    if not app_id or not app_secret or not short_token:
        print(
            "Set FB_APP_ID, FB_APP_SECRET, and FB_SHORT_LIVED_TOKEN as environment variables first."
        )
        sys.exit(1)

    print("Exchanging short-lived token for a long-lived one...")
    exchange = _get(
        "oauth/access_token",
        {
            "grant_type": "fb_exchange_token",
            "client_id": app_id,
            "client_secret": app_secret,
            "fb_exchange_token": short_token,
        },
    )
    long_token = exchange.get("access_token")
    if not long_token:
        print(f"No access_token in response: {exchange}")
        sys.exit(1)

    print("Looking up the Facebook Pages this token can manage...")
    pages = _get("me/accounts", {"access_token": long_token}).get("data", [])
    if not pages:
        print(
            "No Pages found for this token. Make sure you granted pages_show_list "
            "when creating the token in the Graph API Explorer, and that your "
            "account actually manages at least one Facebook Page."
        )
        sys.exit(1)

    ig_account_id = None
    ig_page_name = None
    for page in pages:
        fields = {"fields": "instagram_business_account,name", "access_token": long_token}
        info = _get(page["id"], fields)
        ig = info.get("instagram_business_account")
        if ig:
            ig_account_id = ig["id"]
            ig_page_name = info.get("name")
            break

    if not ig_account_id:
        print(
            "None of your Pages have a linked Instagram Business/Creator account. "
            "Link one in the Instagram app (Settings -> Account type -> switch to "
            "Business/Creator, then connect a Facebook Page) and try again."
        )
        sys.exit(1)

    with open(OUT_FILE, "w") as f:
        f.write(f"INSTAGRAM_ACCESS_TOKEN={long_token}\n")
        f.write(f"INSTAGRAM_BUSINESS_ACCOUNT_ID={ig_account_id}\n")

    print(f"\nFound Instagram Business account linked via Page '{ig_page_name}'.")
    print(f"Credentials written to: {OUT_FILE}")
    print("Open that file yourself, copy both values into Railway, then delete the file.")
    print("Note: this access token expires in ~60 days — re-run this script to refresh it.")


if __name__ == "__main__":
    main()
