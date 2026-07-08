"""Provider factory selection and proxy conversion with mocked frames —
no network calls."""
import numpy as np
import pandas as pd
import pytest

import config
from mcxbot import data_providers
from mcxbot.data_providers.base import latest_bar_date
from mcxbot.data_providers.yfinance_proxy import YFinanceProxyProvider


def test_factory_defaults_to_proxy_provider(monkeypatch):
    monkeypatch.delenv("DHAN_CLIENT_ID", raising=False)
    monkeypatch.delenv("DHAN_ACCESS_TOKEN", raising=False)
    warnings = []
    provider = data_providers.get_provider(warnings)
    assert provider.name == "YF_PROXY"
    assert warnings == []


def test_factory_selects_dhan_when_creds_present(monkeypatch):
    monkeypatch.setenv("DHAN_CLIENT_ID", "client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "token")
    provider = data_providers.get_provider([])
    assert provider.name == "DHAN"


def _mock_download_frame(tickers, n=80):
    dates = pd.bdate_range("2026-01-01", periods=n)
    cols = {}
    for t in tickers:
        base = 84.0 if t == config.USDINR_TICKER else 2400.0
        for field in ("Open", "High", "Low", "Close"):
            cols[(t, field)] = np.full(n, base)
        cols[(t, "Volume")] = np.full(n, 1000.0)
    return pd.DataFrame(cols, index=dates)


def test_proxy_provider_converts_gold(monkeypatch):
    tickers_seen = {}

    def fake_download(tickers, **kwargs):
        tickers_seen["tickers"] = tickers
        return _mock_download_frame(tickers)

    monkeypatch.setattr("mcxbot.data_providers.yfinance_proxy.yf.download",
                        fake_download)
    warnings = []
    out = YFinanceProxyProvider().fetch_history(["GOLD"], warnings)
    assert config.USDINR_TICKER in tickers_seen["tickers"]
    assert "GOLD" in out
    expected = 2400.0 * 84.0 * (10 / config.TROY_OZ_G) * 1.06
    assert out["GOLD"]["Close"].iloc[-1] == pytest.approx(expected)
    assert warnings == []


def test_proxy_provider_skips_short_history(monkeypatch):
    monkeypatch.setattr(
        "mcxbot.data_providers.yfinance_proxy.yf.download",
        lambda tickers, **kw: _mock_download_frame(tickers, n=10))
    warnings = []
    out = YFinanceProxyProvider().fetch_history(["GOLD"], warnings)
    assert out == {}
    assert any("only 10 bars" in w for w in warnings)


def test_proxy_provider_fails_soft_without_fx(monkeypatch):
    def fake_download(tickers, **kwargs):
        return _mock_download_frame([t for t in tickers
                                     if t != config.USDINR_TICKER])

    monkeypatch.setattr("mcxbot.data_providers.yfinance_proxy.yf.download",
                        fake_download)
    warnings = []
    out = YFinanceProxyProvider().fetch_history(["GOLD"], warnings)
    assert out == {}
    assert any("USDINR" in w for w in warnings)


def test_latest_bar_date():
    dates = pd.bdate_range("2026-07-01", periods=5)
    df = pd.DataFrame({"Close": range(5)}, index=dates)
    assert latest_bar_date({"GOLD": df}, "1999-01-01") == "2026-07-07"
    assert latest_bar_date({}, "1999-01-01") == "1999-01-01"
