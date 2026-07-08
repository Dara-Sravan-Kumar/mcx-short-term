"""Dhan API v2 adapter — real MCX futures candles when DHAN_CLIENT_ID and
DHAN_ACCESS_TOKEN are set in .env.

Flow per run:
1. Download (and cache for a day in data/) Dhan's instrument master CSV.
2. For each commodity, resolve the near-month MCX future's security id —
   the contract whose expiry is nearest but at least MIN_DAYS_TO_EXPIRY away
   (avoids trading signals on a contract about to expire).
3. POST /v2/charts/historical for ~1y of daily candles.

Every failure is a warning + missing commodity, never an exception — the
orchestrator falls back to the yfinance proxy provider when nothing loads.
Prices come back already in MCX INR quotes, so no conversion is applied.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

import config

INSTRUMENT_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
MASTER_CACHE = config.DATA_DIR / "dhan_scrip_master.csv"
MASTER_MAX_AGE_HOURS = 24
MIN_DAYS_TO_EXPIRY = 5


class DhanProvider:
    name = "DHAN"

    def __init__(self, creds: dict):
        self.client_id = creds["client_id"]
        self.access_token = creds["access_token"]

    # ------------------------------------------------------------- instruments
    def _load_master(self, warnings: list[str]) -> list[dict] | None:
        try:
            if MASTER_CACHE.exists():
                age = datetime.now() - datetime.fromtimestamp(MASTER_CACHE.stat().st_mtime)
                if age < timedelta(hours=MASTER_MAX_AGE_HOURS):
                    text = MASTER_CACHE.read_text(encoding="utf-8", errors="replace")
                    return list(csv.DictReader(io.StringIO(text)))
            resp = requests.get(INSTRUMENT_MASTER_URL, timeout=60)
            resp.raise_for_status()
            MASTER_CACHE.parent.mkdir(parents=True, exist_ok=True)
            MASTER_CACHE.write_text(resp.text, encoding="utf-8")
            return list(csv.DictReader(io.StringIO(resp.text)))
        except Exception as exc:
            warnings.append(f"Dhan instrument master unavailable ({exc})")
            return None

    @staticmethod
    def _field(row: dict, *names: str) -> str:
        """Instrument-master column names have shifted between Dhan releases;
        try each known alias."""
        for n in names:
            if n in row and row[n]:
                return str(row[n]).strip()
        return ""

    def _resolve_security_ids(self, commodities: list[str],
                              warnings: list[str]) -> dict[str, str]:
        rows = self._load_master(warnings)
        if rows is None:
            return {}
        today = datetime.now().date()
        best: dict[str, tuple[datetime, str]] = {}
        for row in rows:
            exch = self._field(row, "SEM_EXM_EXCH_ID", "EXCH_ID").upper()
            instrument = self._field(row, "SEM_INSTRUMENT_NAME", "INSTRUMENT").upper()
            if exch != "MCX" or instrument != "FUTCOM":
                continue
            symbol_root = self._field(row, "SM_SYMBOL_NAME", "SEM_SYMBOL_NAME",
                                      "SYMBOL_NAME").upper()
            trading_symbol = self._field(row, "SEM_TRADING_SYMBOL",
                                         "TRADING_SYMBOL").upper()
            expiry_raw = self._field(row, "SEM_EXPIRY_DATE", "EXPIRY_DATE")
            sec_id = self._field(row, "SEM_SMST_SECURITY_ID", "SECURITY_ID")
            if not sec_id or not expiry_raw:
                continue
            try:
                expiry = datetime.strptime(expiry_raw[:10], "%Y-%m-%d")
            except ValueError:
                continue
            if (expiry.date() - today).days < MIN_DAYS_TO_EXPIRY:
                continue
            for commodity in commodities:
                trade_symbol = config.COMMODITIES[commodity]["trade_symbol"].upper()
                if symbol_root == trade_symbol or trading_symbol.startswith(trade_symbol + "-"):
                    if commodity not in best or expiry < best[commodity][0]:
                        best[commodity] = (expiry, sec_id)

        resolved = {c: sec_id for c, (_, sec_id) in best.items()}
        for c in commodities:
            if c not in resolved:
                warnings.append(f"{c}: no near-month {config.COMMODITIES[c]['trade_symbol']} "
                                "contract found in Dhan instrument master")
        return resolved

    # ---------------------------------------------------------------- candles
    def _fetch_candles(self, security_id: str, warnings: list[str],
                       label: str) -> pd.DataFrame | None:
        to_date = datetime.now().date()
        from_date = to_date - timedelta(days=370)
        payload = {
            "securityId": security_id,
            "exchangeSegment": "MCX_COMM",
            "instrument": "FUTCOM",
            "fromDate": from_date.isoformat(),
            "toDate": to_date.isoformat(),
        }
        headers = {"access-token": self.access_token, "client-id": self.client_id,
                   "Content-Type": "application/json"}
        try:
            resp = requests.post(f"{config.DHAN_API_BASE}/charts/historical",
                                 json=payload, headers=headers,
                                 timeout=config.DHAN_TIMEOUT)
            if resp.status_code >= 400:
                warnings.append(f"{label}: Dhan candles HTTP {resp.status_code}: "
                                f"{resp.text[:120]}")
                return None
            data = resp.json()
            opens, highs = data.get("open"), data.get("high")
            lows, closes = data.get("low"), data.get("close")
            vols, stamps = data.get("volume"), data.get("timestamp")
            if not closes or not stamps:
                warnings.append(f"{label}: Dhan returned no candles")
                return None
            idx = pd.to_datetime(pd.Series(stamps), unit="s")
            df = pd.DataFrame({"Open": opens, "High": highs, "Low": lows,
                               "Close": closes, "Volume": vols},
                              index=pd.DatetimeIndex(idx).tz_localize(None).normalize())
            df = df[~df.index.duplicated(keep="last")].sort_index()
            return df[df["Close"].notna()]
        except Exception as exc:
            warnings.append(f"{label}: Dhan candle fetch failed ({exc})")
            return None

    def fetch_history(self, commodities: list[str],
                      warnings: list[str]) -> dict[str, pd.DataFrame]:
        commodities = [c for c in commodities if c in config.COMMODITIES]
        sec_ids = self._resolve_security_ids(commodities, warnings)
        out: dict[str, pd.DataFrame] = {}
        for commodity, sec_id in sec_ids.items():
            df = self._fetch_candles(sec_id, warnings, commodity)
            if df is None:
                continue
            if len(df) < config.MIN_HISTORY_BARS:
                warnings.append(f"{commodity}: only {len(df)} Dhan bars - skipped")
                continue
            out[commodity] = df
        return out
