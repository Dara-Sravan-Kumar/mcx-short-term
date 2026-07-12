"""Provider factory: real-MCX-quote brokers iff credentials are configured
(Fyers first — free data; then Dhan), else the free yfinance
international-proxy provider. Never raises — a broken broker config degrades
to the proxy provider with a warning."""
from __future__ import annotations

import config
from mcxbot.data_providers.base import MarketDataProvider, latest_bar_date  # noqa: F401
from mcxbot.data_providers.yfinance_proxy import YFinanceProxyProvider


def get_provider(warnings: list[str]) -> "MarketDataProvider":
    fyers_creds = config.fyers_settings()
    if fyers_creds["app_id"] and fyers_creds["secret_id"]:
        try:
            from mcxbot.data_providers.fyers import FyersProvider
            return FyersProvider(fyers_creds)
        except Exception as exc:
            warnings.append(f"Fyers provider init failed ({exc}) - "
                            "trying the next provider")
    creds = config.dhan_settings()
    if creds["client_id"] and creds["access_token"]:
        try:
            from mcxbot.data_providers.dhan import DhanProvider
            return DhanProvider(creds)
        except Exception as exc:
            warnings.append(f"Dhan provider init failed ({exc}) - "
                            "falling back to yfinance proxies")
    return YFinanceProxyProvider()
