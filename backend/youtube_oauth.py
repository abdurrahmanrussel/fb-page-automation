#!/usr/bin/env python3
"""One-time YouTube OAuth helper for the Prime Seed BD tenant.

Run this LOCALLY (never in production) to obtain the Google OAuth refresh token
the deployed bot uses to upload videos to YouTube. The three values it prints
go into backend/.env (and the Render dashboard) as:

    PRIMESEEDBD_YOUTUBE_CLIENT_ID
    PRIMESEEDBD_YOUTUBE_CLIENT_SECRET
    PRIMESEEDBD_YOUTUBE_REFRESH_TOKEN

The deployed bot builds a google.oauth2.credentials.Credentials object from
those three values and refreshes the 1-hour access tokens automatically, so no
browser is ever needed in production.

PREREQUISITES
-------------
1. In the Google Cloud Console create (or pick) a project and enable the
   "YouTube Data API v3".
2. APIs & Services -> Credentials -> Create Credentials -> OAuth client ID ->
   Application type "Desktop app". Download the JSON and save it next to this
   script as  youtube_client_secret.json  (or pass --secrets <path>).
3. OAuth consent screen -> add the Prime Seed BD Google account as a Test User.
   Until the app passes Google's verification (the youtube.upload scope is
   sensitive), only Test Users can authorize.

FLOW
----
  python youtube_oauth.py authorize

  #   A browser opens automatically; log in as the Prime Seed BD Google
  #   account and approve the youtube.upload permission. A local callback
  #   server captures the authorization code and exchanges it for tokens.

  #   -> prints PRIMESEEDBD_YOUTUBE_CLIENT_ID / CLIENT_SECRET / REFRESH_TOKEN
  #      to paste into backend/.env + Render.

Requires the official Google client libraries:
    pip install google-api-python-client google-auth-oauthlib
"""

import argparse
import json
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SECRETS = os.path.join(HERE, "youtube_client_secret.json")
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def _load_client_info(path):
    """Read client_id + client_secret from the downloaded Desktop-app JSON."""
    if not os.path.exists(path):
        sys.exit(
            f"ERROR: client secrets not found: {path}\n"
            f"Download the Desktop-app OAuth client JSON from the Google Cloud "
            f"Console and save it as {path} (or pass --secrets <path>)."
        )
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    block = data.get("installed") or data.get("web") or {}
    client_id = block.get("client_id")
    client_secret = block.get("client_secret")
    if not client_id or not client_secret:
        sys.exit(f"ERROR: could not read client_id/client_secret from {path}.")
    return client_id, client_secret


def cmd_authorize(args):
    client_id, client_secret = _load_client_info(args.secrets)
    flow = InstalledAppFlow.from_client_secrets_file(args.secrets, SCOPES)
    # run_local_server opens a browser, spins up a localhost callback server,
    # captures the auth code and exchanges it for tokens in one shot.
    creds = flow.run_local_server(port=args.port)
    refresh_token = creds.refresh_token
    if not refresh_token:
        sys.exit(
            "ERROR: no refresh token returned. Re-authorize and make sure to "
            "complete the consent prompt."
        )
    print("\nDone. Add these to backend/.env AND the Render dashboard:")
    print(f"PRIMESEEDBD_YOUTUBE_CLIENT_ID={client_id}")
    print(f"PRIMESEEDBD_YOUTUBE_CLIENT_SECRET={client_secret}")
    print(f"PRIMESEEDBD_YOUTUBE_REFRESH_TOKEN={refresh_token}")
    print("\nRestart the bot afterwards. The 1-hour access tokens are refreshed")
    print("automatically from the refresh token, so you only need to do this once.")


def main():
    p = argparse.ArgumentParser(
        description="YouTube OAuth helper for the Prime Seed BD tenant.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser(
        "authorize",
        help="Run the browser OAuth flow and print the refresh token.",
    )
    a.add_argument("--secrets", default=DEFAULT_SECRETS,
                   help="Path to the Google Desktop-app client_secret JSON.")
    a.add_argument("--port", type=int, default=0,
                   help="Local callback port (0 = random free port).")
    a.set_defaults(func=cmd_authorize)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
