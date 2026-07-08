"""v1 primary provider: international futures/ETC proxies via yfinance,
converted to MCX-equivalent INR quotes with USDINR (mcxbot/contracts.py).

Same batched-download-with-per-ticker-resilience pattern as stockbot's
market_data.py; USDINR=X rides in the same batch.
"""
from __future__ import annotations

import pandas as pd
import yfinance as yf

import config
from mcxbot import contracts


class YFinanceProxyProvider:
    name = "YF_PROXY"

    def fetch_history(self, commodities: list[str],
                      warnings: list[str]) -> dict[str, pd.DataFrame]:
        commodities = [c for c in commodities if c in config.COMMODITIES]
        if not commodities:
            return {}
        proxy_by_commodity = {c: config.COMMODITIES[c]["proxy"] for c in commodities}
        tickers = sorted(set(proxy_by_commodity.values()) | {config.USDINR_TICKER})

        try:
            raw = yf.download(
                tickers,
                period=config.HISTORY_PERIOD,
                interval="1d",
                group_by="ticker",
                auto_adjust=False,
                threads=True,
                progress=False,
            )
        except Exception as exc:  # network failure etc.
            warnings.append(f"yfinance batch download failed: {exc}")
            return {}

        def extract(ticker: str) -> pd.DataFrame | None:
            try:
                df = raw[ticker] if isinstance(raw.columns, pd.MultiIndex) else raw
                df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(how="all")
                df = df[df["Close"].notna()]
                return df if len(df) else None
            except Exception:
                return None

        fx_frame = extract(config.USDINR_TICKER)
        if fx_frame is None:
            warnings.append("USDINR=X unavailable - cannot convert proxy prices, "
                            "no market data this run")
            return {}
        usdinr = fx_frame["Close"]

        out: dict[str, pd.DataFrame] = {}
        for commodity in commodities:
            spec = config.COMMODITIES[commodity]
            df = extract(spec["proxy"])
            if df is None:
                warnings.append(f"{commodity}: proxy {spec['proxy']} data "
                                "extraction failed - skipped")
                continue
            if len(df) < config.MIN_HISTORY_BARS:
                warnings.append(f"{commodity}: only {len(df)} bars of history - skipped")
                continue
            try:
                out[commodity] = contracts.convert_proxy_history(df, spec, usdinr)
            except Exception as exc:
                warnings.append(f"{commodity}: proxy conversion failed ({exc}) - skipped")
        return out
