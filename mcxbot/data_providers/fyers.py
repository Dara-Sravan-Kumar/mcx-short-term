"""Fyers API v3 adapter — real MCX futures candles (data APIs are free).

Auth model (documented v3 flow — no fragile TOTP scraping):
- Bootstrap (~every 15 days when the refresh token dies): run
  `python fyers_login.py`, log in via the browser, paste the auth code.
  Access + refresh tokens land in data/fyers_token.json.
- Every run: the cached access token expires daily, so when it was issued on
  a previous day it is refreshed automatically with the refresh token +
  FYERS_PIN (validate-refresh-token endpoint) and the cache is rewritten.

Flow per run (mirrors the Dhan adapter):
1. Download (and cache for a day in data/) Fyers' MCX commodity symbol
   master CSV.
2. For each commodity, resolve the near-month future's ticker
   (MCX:GOLDM25AUGFUT style) — nearest expiry at least MIN_DAYS_TO_EXPIRY
   away.
3. GET /data/history (resolution=D, cont_flag=1) for ~1y of daily candles.
   cont_flag=1 stitches prior contracts so indicators get full history even
   on a recently listed near-month contract.

Every failure is a warning + missing commodity, never an exception — the
orchestrator falls back to the yfinance proxy provider when nothing loads.
Prices come back already in MCX INR quotes, so no conversion is applied.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

import config

SYMBOL_MASTER_URL = "https://public.fyers.in/sym_details/MCX_COM.csv"
MASTER_CACHE = config.DATA_DIR / "fyers_mcx_master.csv"
# Fyers allows one active access token per app, and both this bot and
# stocks-short-term share the app — so they must share one token cache
# (FYERS_TOKEN_PATH in .env) or their daily refreshes invalidate each other.
TOKEN_CACHE = config.DATA_DIR / "fyers_token.json"  # default when env unset
MASTER_MAX_AGE_HOURS = 24
MIN_DAYS_TO_EXPIRY = 5

# Headerless symbol-master CSV: expiry epoch is column 8 and the ticker
# column 9 in the layout Fyers has published for years, but both are located
# heuristically as a fallback in case columns shift (same spirit as the Dhan
# adapter's column aliases).
EXPIRY_COL = 8
TICKER_COL = 9
_TICKER_RE = re.compile(r"^MCX:[A-Z]+\d{2}[A-Z]{3}FUT$")
_EPOCH_MIN, _EPOCH_MAX = 1_000_000_000, 2_000_000_000   # 2001..2033


def app_id_hash(app_id: str, secret_id: str) -> str:
    return hashlib.sha256(f"{app_id}:{secret_id}".encode()).hexdigest()


def token_cache_path() -> Path:
    import os
    override = os.getenv("FYERS_TOKEN_PATH", "").strip()
    return Path(override) if override else Path(TOKEN_CACHE)


def load_token_cache() -> dict | None:
    try:
        return json.loads(token_cache_path().read_text(encoding="utf-8"))
    except Exception:
        return None


def save_token_cache(cache: dict) -> None:
    path = token_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, indent=2), encoding="utf-8")


def refresh_access_token(creds: dict, cache: dict,
                         warnings: list[str]) -> dict | None:
    """Mint a fresh daily access token from the ~15-day refresh token."""
    if not cache.get("refresh_token"):
        warnings.append("Fyers: no refresh token cached - run fyers_login.py")
        return None
    if not creds["pin"]:
        warnings.append("Fyers: FYERS_PIN not set in .env - cannot auto-refresh "
                        "the daily access token")
        return None
    try:
        resp = requests.post(
            f"{config.FYERS_API_BASE}/validate-refresh-token",
            json={"grant_type": "refresh_token",
                  "appIdHash": app_id_hash(creds["app_id"], creds["secret_id"]),
                  "refresh_token": cache["refresh_token"],
                  "pin": creds["pin"]},
            timeout=config.FYERS_TIMEOUT)
        data = resp.json()
        if resp.status_code >= 400 or data.get("s") != "ok" or not data.get("access_token"):
            warnings.append(f"Fyers token refresh failed ({data.get('message', resp.status_code)}) "
                            "- if the refresh token expired (~15 days), run fyers_login.py")
            return None
    except Exception as exc:
        warnings.append(f"Fyers token refresh failed ({exc})")
        return None
    cache = {**cache, "access_token": data["access_token"],
             "issued": datetime.now().strftime("%Y-%m-%d")}
    save_token_cache(cache)
    return cache


class FyersProvider:
    name = "FYERS"

    def __init__(self, creds: dict):
        self.creds = creds

    # ---------------------------------------------------------------- token
    def _ensure_token(self, warnings: list[str], force_refresh: bool = False) -> str | None:
        cache = load_token_cache()
        if cache is None:
            warnings.append("Fyers: no token cache found - run fyers_login.py once "
                            "to authorize")
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        if force_refresh or cache.get("issued") != today or not cache.get("access_token"):
            cache = refresh_access_token(self.creds, cache, warnings)
            if cache is None:
                return None
        return cache["access_token"]

    # ----------------------------------------------------------- instruments
    def _load_master(self, warnings: list[str]) -> list[list[str]] | None:
        try:
            if MASTER_CACHE.exists():
                age = datetime.now() - datetime.fromtimestamp(MASTER_CACHE.stat().st_mtime)
                if age < timedelta(hours=MASTER_MAX_AGE_HOURS):
                    text = MASTER_CACHE.read_text(encoding="utf-8", errors="replace")
                    return list(csv.reader(io.StringIO(text)))
            resp = requests.get(SYMBOL_MASTER_URL, timeout=60)
            resp.raise_for_status()
            MASTER_CACHE.parent.mkdir(parents=True, exist_ok=True)
            MASTER_CACHE.write_text(resp.text, encoding="utf-8")
            return list(csv.reader(io.StringIO(resp.text)))
        except Exception as exc:
            warnings.append(f"Fyers symbol master unavailable ({exc})")
            return None

    @staticmethod
    def _row_ticker(row: list[str]) -> str | None:
        if len(row) > TICKER_COL and _TICKER_RE.match(row[TICKER_COL].strip()):
            return row[TICKER_COL].strip()
        for cell in row:                       # fallback: layout shifted
            if _TICKER_RE.match(cell.strip()):
                return cell.strip()
        return None

    @staticmethod
    def _row_expiry(row: list[str]) -> datetime | None:
        candidates = []
        if len(row) > EXPIRY_COL:
            candidates.append(row[EXPIRY_COL])
        candidates += [c for i, c in enumerate(row) if i != EXPIRY_COL]
        for cell in candidates:
            try:
                epoch = int(float(cell.strip()))
            except (ValueError, AttributeError):
                continue
            if _EPOCH_MIN <= epoch <= _EPOCH_MAX:
                return datetime.fromtimestamp(epoch)
        return None

    def _resolve_symbols(self, commodities: list[str],
                         warnings: list[str]) -> dict[str, str]:
        rows = self._load_master(warnings)
        if rows is None:
            return {}
        today = datetime.now().date()
        roots = {c: config.COMMODITIES[c]["trade_symbol"].upper() for c in commodities}
        best: dict[str, tuple[datetime, str]] = {}
        for row in rows:
            ticker = self._row_ticker(row)
            if ticker is None:
                continue
            expiry = self._row_expiry(row)
            if expiry is None or (expiry.date() - today).days < MIN_DAYS_TO_EXPIRY:
                continue
            body = ticker[len("MCX:"):]
            for commodity, root in roots.items():
                # exact root match: GOLDM25AUGFUT yes, GOLDM being a prefix of
                # nothing else matters because \d{2} must follow immediately
                if re.match(rf"^{root}\d{{2}}[A-Z]{{3}}FUT$", body):
                    if commodity not in best or expiry < best[commodity][0]:
                        best[commodity] = (expiry, ticker)

        resolved = {c: ticker for c, (_, ticker) in best.items()}
        for c in commodities:
            if c not in resolved:
                warnings.append(f"{c}: no near-month {roots[c]} contract found "
                                "in Fyers symbol master")
        return resolved

    # ---------------------------------------------------------------- candles
    def _fetch_candles(self, symbol: str, token: str, warnings: list[str],
                       label: str) -> pd.DataFrame | None | str:
        """Returns a DataFrame, None on failure, or "AUTH" on HTTP 401."""
        to_date = datetime.now().date()
        from_date = to_date - timedelta(days=config.FYERS_HISTORY_DAYS)
        params = {
            "symbol": symbol,
            "resolution": "D",
            "date_format": "1",
            "range_from": from_date.isoformat(),
            "range_to": to_date.isoformat(),
            "cont_flag": "1",
        }
        headers = {"Authorization": f"{self.creds['app_id']}:{token}"}
        try:
            resp = requests.get(f"{config.FYERS_DATA_BASE}/history",
                                params=params, headers=headers,
                                timeout=config.FYERS_TIMEOUT)
            if resp.status_code == 401:
                return "AUTH"
            data = resp.json()
            if resp.status_code >= 400 or data.get("s") != "ok":
                warnings.append(f"{label}: Fyers candles HTTP {resp.status_code}: "
                                f"{str(data.get('message', ''))[:120]}")
                return None
            candles = data.get("candles") or []
            if not candles:
                warnings.append(f"{label}: Fyers returned no candles")
                return None
            frame = pd.DataFrame(candles, columns=["ts", "Open", "High", "Low",
                                                   "Close", "Volume"])
            # epoch stamps are IST session dates — convert before .normalize()
            # or bars stamped at 00:00 IST land on the prior UTC day
            idx = (pd.to_datetime(frame.pop("ts"), unit="s", utc=True)
                   .dt.tz_convert("Asia/Kolkata").dt.tz_localize(None).dt.normalize())
            frame.index = pd.DatetimeIndex(idx)
            frame = frame[~frame.index.duplicated(keep="last")].sort_index()
            return frame[frame["Close"].notna()]
        except Exception as exc:
            warnings.append(f"{label}: Fyers candle fetch failed ({exc})")
            return None

    def fetch_history(self, commodities: list[str],
                      warnings: list[str]) -> dict[str, pd.DataFrame]:
        commodities = [c for c in commodities if c in config.COMMODITIES]
        token = self._ensure_token(warnings)
        if token is None:
            return {}
        symbols = self._resolve_symbols(commodities, warnings)
        out: dict[str, pd.DataFrame] = {}
        retried_auth = False
        for commodity, symbol in symbols.items():
            df = self._fetch_candles(symbol, token, warnings, commodity)
            if isinstance(df, str):            # AUTH: token died mid-run
                if retried_auth:
                    warnings.append(f"{commodity}: Fyers auth failed after refresh - skipped")
                    continue
                retried_auth = True
                token = self._ensure_token(warnings, force_refresh=True)
                if token is None:
                    warnings.append("Fyers: token refresh failed mid-run - aborting fetch")
                    break
                df = self._fetch_candles(symbol, token, warnings, commodity)
                if isinstance(df, str):
                    warnings.append(f"{commodity}: Fyers auth still failing - skipped")
                    continue
            if df is None:
                continue
            if len(df) < config.MIN_HISTORY_BARS:
                warnings.append(f"{commodity}: only {len(df)} Fyers bars - skipped")
                continue
            out[commodity] = df
        return out
