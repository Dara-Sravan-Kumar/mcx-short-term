"""Provider contract: every data source returns the same shape.

fetch_history() -> {commodity_key: DataFrame[Open, High, Low, Close, Volume]}
with daily bars quoted in MCX-equivalent INR units (config.COMMODITIES
quote_unit), keyed by the commodity key ("GOLD", "CRUDEOIL", ...). Everything
downstream (indicators, signals, paper) is provider-agnostic.
"""
from __future__ import annotations

from typing import Protocol

import pandas as pd


class MarketDataProvider(Protocol):
    name: str

    def fetch_history(self, commodities: list[str],
                      warnings: list[str]) -> dict[str, pd.DataFrame]:
        """Daily OHLCV in MCX-equivalent INR per commodity. Failures become
        warnings (and missing keys), never exceptions."""
        ...


def latest_bar_date(history: dict[str, pd.DataFrame], fallback: str) -> str:
    """Most recent bar date across all commodities (YYYY-MM-DD)."""
    dates = [df.index[-1] for df in history.values() if len(df)]
    if not dates:
        return fallback
    return max(dates).strftime("%Y-%m-%d")
