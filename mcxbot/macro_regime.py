"""Global macro regime for the strategy ledger's context row and the
macro-tailwind toggle: dollar index, US 10Y yield, S&P 500, USDINR, VIX via
yfinance. Ported from stockbot/market_regime.py (same batched-download,
degrade-gracefully shape); commodity drivers replace Nifty internals.
"""
from __future__ import annotations

import pandas as pd
import yfinance as yf

import config

REGIME_PERIOD = "6mo"   # enough daily bars for a 50-day SMA


def _trend_regime(close: pd.Series) -> str | None:
    if len(close) < 50:
        return None
    sma20 = close.rolling(20).mean().iloc[-1]
    sma50 = close.rolling(50).mean().iloc[-1]
    last = close.iloc[-1]
    if last > sma20 > sma50:
        return "UPTREND"
    if last < sma20 < sma50:
        return "DOWNTREND"
    return "SIDEWAYS"


def _vix_regime(level: float | None) -> str | None:
    if level is None:
        return None
    if level < config.VIX_LOW_MAX:
        return "LOW"
    if level > config.VIX_HIGH_MIN:
        return "HIGH"
    return "NORMAL"


def _day_return_pct(close: pd.Series) -> float | None:
    """Latest bar's % change vs the prior bar."""
    if len(close) < 2:
        return None
    prev, last = float(close.iloc[-2]), float(close.iloc[-1])
    if prev == 0:
        return None
    return round((last / prev - 1) * 100, 2)


def _extract_close(raw, ticker: str, warnings: list[str], label: str) -> pd.Series | None:
    try:
        frame = raw[ticker] if isinstance(raw.columns, pd.MultiIndex) else raw
        close = frame["Close"].dropna()
        return close if len(close) else None
    except Exception as exc:
        warnings.append(f"macro_regime: {label} extraction failed ({exc})")
        return None


def fetch_regime(warnings: list[str]) -> dict:
    """Returns DXY/US10Y/S&P/USDINR/VIX fields; None on any failure (never
    blocks the run — this is context for the ledger, not a hard gate)."""
    result = {
        "dxy_close": None, "dxy_return_pct": None, "dxy_regime": None,
        "us10y_yield": None, "us10y_change": None,
        "sp500_return_pct": None,
        "usdinr": None, "usdinr_return_pct": None,
        "vix": None, "vix_regime": None,
        "risk_off": None, "global_crash": None,
    }
    tickers = [config.DXY_TICKER, config.US10Y_TICKER, config.SP500_TICKER,
               config.USDINR_TICKER, config.VIX_TICKER]
    try:
        raw = yf.download(
            tickers,
            period=REGIME_PERIOD,
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            threads=True,
            progress=False,
        )
    except Exception as exc:  # network failure etc.
        warnings.append(f"macro_regime: yfinance download failed ({exc}) - regime unavailable")
        return result

    dxy = _extract_close(raw, config.DXY_TICKER, warnings, "DXY")
    if dxy is not None:
        result["dxy_close"] = round(float(dxy.iloc[-1]), 2)
        result["dxy_return_pct"] = _day_return_pct(dxy)
        result["dxy_regime"] = _trend_regime(dxy)

    us10y = _extract_close(raw, config.US10Y_TICKER, warnings, "US10Y")
    if us10y is not None:
        result["us10y_yield"] = round(float(us10y.iloc[-1]), 3)
        if len(us10y) >= 2:
            result["us10y_change"] = round(float(us10y.iloc[-1] - us10y.iloc[-2]), 3)

    sp500 = _extract_close(raw, config.SP500_TICKER, warnings, "S&P 500")
    if sp500 is not None:
        result["sp500_return_pct"] = _day_return_pct(sp500)
        if result["sp500_return_pct"] is not None:
            result["global_crash"] = (
                result["sp500_return_pct"] <= config.GLOBAL_CRASH_THRESHOLD_PCT)

    usdinr = _extract_close(raw, config.USDINR_TICKER, warnings, "USDINR")
    if usdinr is not None:
        result["usdinr"] = round(float(usdinr.iloc[-1]), 4)
        result["usdinr_return_pct"] = _day_return_pct(usdinr)

    vix = _extract_close(raw, config.VIX_TICKER, warnings, "VIX")
    if vix is not None:
        level = round(float(vix.iloc[-1]), 2)
        result["vix"] = level
        result["vix_regime"] = _vix_regime(level)

    if result["vix_regime"] is not None and result["sp500_return_pct"] is not None:
        result["risk_off"] = (result["vix_regime"] == "HIGH"
                              and result["sp500_return_pct"] < 0)

    return result
