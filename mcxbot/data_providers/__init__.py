"""Provider factory: Dhan (real MCX quotes) iff credentials are configured,
else the free yfinance international-proxy provider. Never raises — a broken
Dhan config degrades to the proxy provider with a warning."""
from __future__ import annotations

import config
from mcxbot.data_providers.base import MarketDataProvider, latest_bar_date  # noqa: F401
from mcxbot.data_providers.yfinance_proxy import YFinanceProxyProvider


def get_provider(warnings: list[str]) -> "MarketDataProvider":
    creds = config.dhan_settings()
    if creds["client_id"] and creds["access_token"]:
        try:
            from mcxbot.data_providers.dhan import DhanProvider
            return DhanProvider(creds)
        except Exception as exc:
            warnings.append(f"Dhan provider init failed ({exc}) - "
                            "falling back to yfinance proxies")
    return YFinanceProxyProvider()
