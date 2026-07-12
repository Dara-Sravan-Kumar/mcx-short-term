"""Tests for the walk-forward backtester (mcxbot/backtest.py)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

import config
from mcxbot import backtest, db
from mcxbot.backtest import BTTrade


def _trending_history(n: int = 180, start: float = 100.0, drift: float = 0.4,
                      seed: int = 7) -> pd.DataFrame:
    """Synthetic daily OHLCV with an upward drift + noise — enough structure
    for the technical channels to fire in both directions over the window."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-01", periods=n)
    close = start + np.cumsum(drift + rng.normal(0, 1.2, n))
    close = np.maximum(close, 5.0)
    high = close + np.abs(rng.normal(0.6, 0.4, n))
    low = close - np.abs(rng.normal(0.6, 0.4, n))
    open_ = close - rng.normal(0, 0.5, n)
    vol = rng.integers(800, 1600, n).astype(float)
    return pd.DataFrame({"Open": open_, "High": high, "Low": low,
                         "Close": close, "Volume": vol}, index=idx)


def test_round_trip_cost_is_positive_and_small():
    cost = backtest.round_trip_cost_pct()
    assert 0 < cost < 1.0  # well under 1% of turnover


def test_summarize_empty():
    s = backtest.summarize([], risk_frac=0.015)
    assert s["trades"] == 0
    assert s["profit_factor"] is None
    assert s["total_return_pct"] == 0.0
    assert s["compounded_return_pct"] == 0.0


def test_summarize_known_trades():
    trades = [
        BTTrade("X", "GOLD", "LONG", "d1", 100, "d2", 103, "TARGET_HIT", 3,
                risk_pct=1.0, gross_pnl_pct=3.0, pnl_pct=3.0, r_multiple=3.0),
        BTTrade("X", "GOLD", "LONG", "d3", 100, "d4", 98, "STOPPED_OUT", 2,
                risk_pct=2.0, gross_pnl_pct=-2.0, pnl_pct=-2.0, r_multiple=-1.0),
    ]
    s = backtest.summarize(trades, risk_frac=0.015)
    assert s["trades"] == 2
    assert s["wins"] == 1 and s["losses"] == 1
    assert s["win_rate"] == 50.0
    assert s["profit_factor"] == pytest.approx(1.5)          # 3.0 / 2.0
    assert s["total_return_pct"] == pytest.approx(1.0)       # 3 + (-2)
    assert s["total_r"] == pytest.approx(2.0)                # 3 + (-1)
    assert s["long_trades"] == 2 and s["short_trades"] == 0


def test_run_backtest_structure_and_bounds():
    histories = {c: _trending_history(seed=i)
                 for i, c in enumerate(["GOLD", "SILVER", "CRUDEOIL"])}
    result = backtest.run_backtest(histories, provider="TEST")

    assert set(result.channel_stats) == set(backtest.BACKTEST_CHANNELS)
    assert result.commodities == ["CRUDEOIL", "GOLD", "SILVER"]
    assert result.bars == 180
    # ranking only contains channels that actually traded, best return first
    for a, b in zip(result.ranking, result.ranking[1:]):
        assert (result.channel_stats[a]["total_return_pct"]
                >= result.channel_stats[b]["total_return_pct"])
    # no NaN / inf pollution anywhere (the risk-floor guards this)
    for t in result.trades:
        assert math.isfinite(t.r_multiple)
        assert abs(t.r_multiple) < 100
    for stats in result.channel_stats.values():
        assert math.isfinite(stats["total_r"])
        assert math.isfinite(stats["compounded_return_pct"])


def test_trades_respect_direction_pnl_sign():
    histories = {"GOLD": _trending_history(seed=3)}
    result = backtest.run_backtest(histories, provider="TEST")
    for t in result.trades:
        sign = 1 if t.direction == "LONG" else -1
        expected_gross = sign * (t.exit_price - t.entry_price) / t.entry_price * 100
        assert t.gross_pnl_pct == pytest.approx(expected_gross, abs=0.02)


def test_save_and_read_backtest_roundtrip():
    histories = {c: _trending_history(seed=i) for i, c in enumerate(["GOLD", "SILVER"])}
    result = backtest.run_backtest(histories, provider="TEST")
    conn = db.connect(":memory:")
    run_id = db.save_backtest(conn, result, note="unit-test")

    run = db.get_latest_backtest_run(conn)
    assert run["id"] == run_id and run["note"] == "unit-test"
    assert run["commodities"] == 2

    ch_stats = db.get_backtest_stats(conn, run_id, scope="CHANNEL")
    assert len(ch_stats) == len(backtest.BACKTEST_CHANNELS)

    trades = db.get_backtest_trades(conn, run_id)
    assert len(trades) == len(result.trades)
    conn.close()
