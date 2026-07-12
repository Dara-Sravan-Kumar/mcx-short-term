"""Daily Fyers auth (as smooth as SEBI rules allow).

Fyers DISABLED programmatic refresh tokens to comply with SEBI, so the daily
access token can no longer be auto-refreshed by the bot — you must do a quick
interactive login each day (the human 2FA is the point of the rule). This script
makes that as painless as possible:

  * it AUTO-OPENS the login page in your browser, and
  * if your app's redirect URI points at localhost, it AUTO-CAPTURES the auth
    code from the redirect (zero copy-paste) via a tiny local server;
  * otherwise it falls back to: log in, then paste the redirect URL back here.

Smoothest setup (one-time): at https://myapi.fyers.in set your app's redirect
URL to  http://127.0.0.1:8790/  and put  FYERS_REDIRECT_URI=http://127.0.0.1:8790/
in .env. Then every morning is just: double-click the launcher, log in, done.

Usage:
    .venv\\Scripts\\python.exe fyers_login.py
    (or double-click fyers_login.bat)
"""
from __future__ import annotations

import http.server
import socketserver
import sys
import time
import webbrowser
from datetime import datetime
from urllib.parse import parse_qs, quote_plus, urlparse

import requests
from dotenv import load_dotenv

import config
from mcxbot.data_providers.fyers import (app_id_hash, load_token_cache,
                                          save_token_cache)


def _is_localhost(uri: str) -> bool:
    return (urlparse(uri).hostname or "") in ("127.0.0.1", "localhost")


def _capture_via_local_server(redirect_uri: str, timeout: int = 300) -> str:
    """Run a one-shot localhost server that catches the OAuth redirect and
    returns its auth code. Returns '' if nothing arrives before timeout."""
    port = urlparse(redirect_uri).port or 80
    captured: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            qs = parse_qs(urlparse(self.path).query)
            code = (qs.get("auth_code") or qs.get("code") or [""])[0]
            if code:
                captured["code"] = code
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            body = ("<h2>MCXBot: Fyers login captured ✓</h2>"
                    "<p>You can close this tab.</p>") if code else (
                    "<h2>No auth code in the redirect.</h2>")
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, *args):  # silence request logging
            pass

    try:
        server = socketserver.TCPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"Could not start local capture server on port {port} ({exc}); "
              "falling back to manual paste.")
        return ""
    server.timeout = 2
    deadline = time.monotonic() + timeout
    print(f"Waiting for the Fyers redirect on http://127.0.0.1:{port}/ ...")
    with server:
        while "code" not in captured and time.monotonic() < deadline:
            server.handle_request()   # blocks up to server.timeout each loop
    return captured.get("code", "")


def main() -> int:
    auto = "--auto" in sys.argv[1:]   # scheduled launch: skip-if-fresh, no paste
    load_dotenv(config.PROJECT_ROOT / ".env")
    creds = config.fyers_settings()
    if not creds["app_id"] or not creds["secret_id"]:
        print("FYERS_APP_ID / FYERS_SECRET_ID missing in .env - create an app "
              "at https://myapi.fyers.in and fill them in first.")
        return 1
    if not creds["pin"]:
        print("WARNING: FYERS_PIN is empty in .env.")

    if auto:
        cache = load_token_cache()
        today = datetime.now().strftime("%Y-%m-%d")
        if cache and cache.get("access_token") and cache.get("issued") == today:
            print("Fyers token already fresh for today - nothing to do.")
            return 0

    auth_url = (f"{config.FYERS_API_BASE}/generate-authcode"
                f"?client_id={quote_plus(creds['app_id'])}"
                f"&redirect_uri={quote_plus(creds['redirect_uri'])}"
                f"&response_type=code&state=mcxbot")

    print("\nOpening the Fyers login page in your browser...")
    opened = webbrowser.open(auth_url)
    if not opened:
        print("Could not auto-open a browser. Open this URL manually:\n")
        print(f"   {auth_url}\n")

    if _is_localhost(creds["redirect_uri"]):
        # zero copy-paste: catch the redirect on localhost
        auth_code = _capture_via_local_server(creds["redirect_uri"])
        if not auth_code:
            if auto:
                print("Login not completed before timeout - will retry on the "
                      "next trigger (or double-click the shortcut).")
                return 1
            print("Timed out waiting for the redirect. Paste it manually below.")
            auth_code = _prompt_for_code()
    elif auto:
        print("Auto mode needs a localhost redirect URI to capture the code; "
              "run the login manually to paste instead.")
        return 1
    else:
        print("\nAfter logging in you'll land on the redirect page. Paste the "
              "ENTIRE redirect URL (or just the auth code) here.\n")
        auth_code = _prompt_for_code()

    if not auth_code:
        print("Could not obtain an auth code.")
        return 1

    resp = requests.post(
        f"{config.FYERS_API_BASE}/validate-authcode",
        json={"grant_type": "authorization_code",
              "appIdHash": app_id_hash(creds["app_id"], creds["secret_id"]),
              "code": auth_code},
        timeout=config.FYERS_TIMEOUT)
    data = resp.json()
    if resp.status_code >= 400 or data.get("s") != "ok" or not data.get("access_token"):
        print(f"Token exchange failed: {data.get('message', resp.text[:200])}")
        return 1

    save_token_cache({
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "issued": datetime.now().strftime("%Y-%m-%d"),
    })
    _write_sibling_tokens(data["access_token"], data.get("refresh_token", ""))
    print("\nSuccess - tokens saved to " + str(config.DATA_DIR / "fyers_token.json"))
    print("Today's runs (incl. the 09:00 discovery) will now use real Fyers MCX "
          "candles. Fyers disabled auto-refresh (SEBI), so re-run this each "
          "trading morning.")
    return 0


def _write_sibling_tokens(access_token: str, refresh_token: str) -> None:
    """Write the fresh token to sibling Fyers bots that share this app but keep
    their own file/format, so one login covers them all. Best-effort per target."""
    import json
    from pathlib import Path
    now = datetime.now()
    for target in getattr(config, "FYERS_EXTRA_TOKEN_TARGETS", []):
        path = Path(target["path"])
        if target.get("format") == "saved_at":
            payload = {"access_token": access_token, "refresh_token": refresh_token,
                       "saved_at": now.isoformat(timespec="seconds")}
        else:
            payload = {"access_token": access_token, "refresh_token": refresh_token,
                       "issued": now.strftime("%Y-%m-%d")}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            print(f"  also wrote token for sibling bot: {path}")
        except OSError as exc:
            print(f"  WARNING: could not write sibling token {path} ({exc})")


def _prompt_for_code() -> str:
    raw = input("Auth code or redirect URL: ").strip()
    if raw.lower().startswith("http"):
        qs = parse_qs(urlparse(raw).query)
        return (qs.get("auth_code") or qs.get("code") or [""])[0]
    return raw


if __name__ == "__main__":
    sys.exit(main())
