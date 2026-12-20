#!/usr/bin/env python3
"""One-time Threads OAuth helper for the Prime Seed BD tenant.

Run this LOCALLY (never in production) to obtain a long-lived (60-day) Threads
user access token + Threads user ID. Those two values are then stored in
backend/.env (and the Render dashboard) as:

    PRIMESEEDBD_THREADS_USER_ID
    PRIMESEEDBD_THREADS_ACCESS_TOKEN

The deployed bot only needs those two values to publish posts.

PREREQUISITES
-------------
1. In the Meta App Dashboard (App settings -> Basic -> Valid OAuth Redirect URIs)
   register a redirect URI, e.g.  https://localhost/callback
   (the exact string you register must be reused below).
2. Add the Prime Seed BD Threads account as a Threads Tester on the app
   (App Roles -> Roles -> Add People -> Threads Tester) and have it accept the
   invitation in Threads settings. Until `threads_content_publish` advanced
   access is granted via App Review, only testers can authorize.

FLOW
----
  # Step A - print the authorization URL to open in a browser:
  python threads_oauth.py auth-url --redirect-uri https://localhost/callback

  #   Log in as the Prime Seed BD Threads account and approve the permissions.
  #   You'll be redirected to:  <redirect_uri>?code=<AUTH_CODE>#_
  #   Copy the `code` value (strip the trailing #_).

  # Step B - exchange the code for a long-lived token:
  python threads_oauth.py exchange --code <AUTH_CODE> --redirect-uri https://localhost/callback

  #   -> prints PRIMESEEDBD_THREADS_USER_ID and PRIMESEEDBD_THREADS_ACCESS_TOKEN
  #      to paste into backend/.env + Render.

  # Step C (later, before the 60-day expiry) - refresh the long-lived token:
  python threads_oauth.py refresh

App credentials are read from backend/.env:
    PRIMESEEDBD_THREADS_APP_ID
    PRIMESEEDBD_THREADS_APP_SECRET
"""

import argparse
import os
import sys
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv

AUTHORIZE_URL = "https://threads.com/oauth/authorize"
TOKEN_URL = "https://graph.threads.com/oauth/access_token"
LONG_LIVED_URL = "https://graph.threads.com/access_token"
REFRESH_URL = "https://graph.threads.com/refresh_access_token"
SCOPES = "threads_basic,threads_content_publish"


def _creds():
    """Load Threads app credentials from backend/.env."""
    load_dotenv()
    app_id = os.getenv("PRIMESEEDBD_THREADS_APP_ID")
    app_secret = os.getenv("PRIMESEEDBD_THREADS_APP_SECRET")
    if not app_id or not app_secret:
        sys.exit(
            "ERROR: PRIMESEEDBD_THREADS_APP_ID and/or "
            "PRIMESEEDBD_THREADS_APP_SECRET are not set in backend/.env."
        )
    return app_id, app_secret


def cmd_auth_url(args):
    app_id, _ = _creds()
    qs = urlencode({
        "client_id": app_id,
        "redirect_uri": args.redirect_uri,
        "scope": SCOPES,
        "response_type": "code",
    })
    url = f"{AUTHORIZE_URL}?{qs}"
    print("Open this URL in your browser and authorize as the Prime Seed BD")
    print("Threads account:\n")
    print(url)
    print("\nAfter approving, you'll be redirected to:")
    print(f"  {args.redirect_uri}?code=<AUTH_CODE>#_")
    print("\nCopy the `code` value (strip the trailing `#_`) and run:")
    print(f"  python threads_oauth.py exchange --code <AUTH_CODE> "
          f"--redirect-uri {args.redirect_uri}")


def cmd_exchange(args):
    app_id, app_secret = _creds()
    code = args.code.strip()
    redirect_uri = args.redirect_uri

    # Step 1: exchange the authorization code for a short-lived token.
    print("Exchanging authorization code for a short-lived token...")
    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": app_id,
            "client_secret": app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code": code,
        },
        timeout=20,
    )
    if not resp.ok:
        sys.exit(f"Short-lived token exchange failed: "
                 f"{resp.status_code} {resp.text}")
    short = resp.json()
    short_token = short["access_token"]
    # user_id is returned as a JSON number; keep it as a string to avoid
    # 64-bit float precision loss for large IDs.
    user_id = str(short["user_id"])
    print(f"  user_id         = {user_id}")
    print("  short-lived token obtained (valid 1 hour).")

    # Step 2: exchange the short-lived token for a long-lived (60-day) token.
    print("Exchanging short-lived token for a long-lived (60-day) token...")
    resp = requests.get(
        LONG_LIVED_URL,
        params={
            "grant_type": "th_exchange_token",
            "client_secret": app_secret,
            "access_token": short_token,
        },
        timeout=20,
    )
    if not resp.ok:
        sys.exit(f"Long-lived token exchange failed: "
                 f"{resp.status_code} {resp.text}")
    data = resp.json()
    long_token = data["access_token"]
    expires_in = data.get("expires_in")
    days = expires_in / 86400 if expires_in else "?"
    print(f"  long-lived token obtained (expires in {expires_in}s = {days} days).")

    print("\nDone. Add these to backend/.env AND the Render dashboard:")
    print(f"PRIMESEEDBD_THREADS_USER_ID={user_id}")
    print(f"PRIMESEEDBD_THREADS_ACCESS_TOKEN={long_token}")
    print("\nRestart the bot afterwards. Refresh the token before it expires")
    print("in 60 days with:  python threads_oauth.py refresh")


def cmd_refresh(args):
    load_dotenv()
    token = os.getenv("PRIMESEEDBD_THREADS_ACCESS_TOKEN")
    if not token:
        sys.exit("ERROR: PRIMESEEDBD_THREADS_ACCESS_TOKEN is not set in backend/.env.")
    print("Refreshing long-lived Threads token...")
    resp = requests.get(
        REFRESH_URL,
        params={"grant_type": "th_refresh_token", "access_token": token},
        timeout=20,
    )
    if not resp.ok:
        sys.exit(f"Refresh failed: {resp.status_code} {resp.text}")
    data = resp.json()
    new_token = data["access_token"]
    expires_in = data.get("expires_in")
    days = expires_in / 86400 if expires_in else "?"
    print(f"  refreshed (expires in {expires_in}s = {days} days).")
    print("\nUpdate backend/.env AND the Render dashboard with the new token:")
    print(f"PRIMESEEDBD_THREADS_ACCESS_TOKEN={new_token}")


def main():
    p = argparse.ArgumentParser(
        description="Threads OAuth helper for the Prime Seed BD tenant.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("auth-url", help="Print the authorization URL to visit.")
    a.add_argument("--redirect-uri", required=True,
                   help="Must exactly match a URI registered in the App Dashboard.")
    a.set_defaults(func=cmd_auth_url)

    e = sub.add_parser("exchange",
                       help="Exchange an auth code for a long-lived token + user ID.")
    e.add_argument("--code", required=True,
                   help="Authorization code from the redirect URL.")
    e.add_argument("--redirect-uri", required=True,
                   help="Must exactly match the one used for `auth-url`.")
    e.set_defaults(func=cmd_exchange)

    r = sub.add_parser("refresh", help="Refresh an existing long-lived token.")
    r.set_defaults(func=cmd_refresh)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
