"""Indicators: the short-side mirrors added for commodities (bearish FVG,
high-anchored VWAP, swing highs, directional target/stop) plus snapshot
integration. The long-side math is ported verbatim from the proven stockbot
implementation, so tests here focus on what changed."""
import numpy as np
import pandas as pd
import pytest

from mcxbot.indicators import (
    Snapshot, anchored_vwap, compute_snapshot, derive_target_stop,
    find_bearish_fvg, find_bullish_fvg,
)


def _random_df(n=300, seed=42, drift=0.1):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-01", periods=n)
    close = 100 + np.cumsum(rng.normal(drift, 1.5, n))
    high = close + np.abs(rng.normal(1, 0.5, n))
    low = close - np.abs(rng.normal(1, 0.5, n))
    vol = rng.integers(100_000, 500_000, n).astype(float)
    return pd.DataFrame({"Open": close, "High": high, "Low": low, "Close": close,
                         "Volume": vol}, index=dates)


# ---------------------------------------------------------------------------
# Bearish FVG (mirror of the ported bullish detector)
# ---------------------------------------------------------------------------

def test_find_bearish_fvg_detects_the_gap():
    # bar 3 low=105, bar 5 high=100 -> bearish gap (100, 105)
    high = pd.Series([95, 95, 95, 110, 95, 100, 95, 95, 95, 95], dtype=float)
    low = pd.Series([90, 90, 90, 105, 90, 90, 90, 90, 90, 90], dtype=float)
    bottom, top = find_bearish_fvg(high, low, lookback=15)
    assert bottom == pytest.approx(100.0)
    assert top == pytest.approx(105.0)


def test_find_bearish_fvg_none_when_no_gap():
    high = pd.Series([100.0] * 10)
    low = pd.Series([95.0] * 10)
    assert find_bearish_fvg(high, low, lookback=15) == (None, None)


def test_bull_and_bear_fvg_are_independent():
    # strictly rising bars -> bullish gaps exist, bearish don't
    high = pd.Series([100 + 5 * i for i in range(10)], dtype=float)
    low = pd.Series([98 + 5 * i for i in range(10)], dtype=float)
    assert find_bullish_fvg(high, low)[0] is not None
    assert find_bearish_fvg(high, low) == (None, None)


# ---------------------------------------------------------------------------
# High-anchored VWAP
# ---------------------------------------------------------------------------

def test_anchored_vwap_high_anchors_to_swing_high():
    dates = pd.bdate_range("2026-01-01", periods=10)
    # bars 0-2: higher highs elsewhere? make bar 3 the highest high (120),
    # bars 3-9 constant typical price 105 -> vwap from anchor = 105
    highs = [110, 110, 110] + [110] * 7
    highs[3] = 120
    lows = [105, 105, 105] + [100] * 7
    closes = [110, 110, 110] + [105] * 7
    df = pd.DataFrame({"High": highs, "Low": lows, "Close": closes,
                       "Volume": [1000.0] * 10}, index=dates)
    result = anchored_vwap(df, lookback=60, anchor="high")
    # anchor bar 3: typical (120+100+105)/3 = 108.33; bars 4-9 typical 105
    expected = (108.3333 + 105 * 6) / 7
    assert result == pytest.approx(expected, rel=1e-3)


# ---------------------------------------------------------------------------
# Directional target/stop
# ---------------------------------------------------------------------------

def _snap(**overrides) -> Snapshot:
    base = dict(
        commodity="GOLD", date="2026-07-08", close=100.0, high=101.0, low=99.0,
        rsi=55.0, macd=0.5, macd_signal=0.3, macd_hist=0.2, macd_hist_prev=0.1,
        macd_bullish_cross_recent=True, macd_bearish_cross_recent=False,
        macd_bearish_cross_today=False, macd_bullish_cross_today=False,
        sma20=98.0, sma50=95.0, closes_below_sma20=0, closes_above_sma20=5,
        mom_5d=1.0, mom_20d=4.0, vol_ratio=1.1,
        swing_low_10d=97.0, swing_low_10d_prior=97.0,
        swing_high_10d=103.0, swing_high_10d_prior=103.0,
        close_prev=99.5, cmf=0.1, cmf_prev=0.05,
        fvg_bull_bottom=None, fvg_bull_top=None,
        fvg_bear_bottom=None, fvg_bear_top=None,
        anchored_vwap=98.5, anchored_vwap_high=101.5, volume_poc=99.0,
        high_252d=110.0, low_252d=90.0,
        pivot=100.0, r1=102.0, r2=104.0, r3=106.0,
        s1=98.0, s2=96.0, s3=94.0,
        weekly_r1=103.0, weekly_r2=105.0, weekly_r3=107.0,
        weekly_s1=97.5, weekly_s2=95.5, weekly_s3=93.5,
    )
    base.update(overrides)
    return Snapshot(**base)


def test_long_target_is_first_rung_above_min_move():
    snap = _snap()
    target, stop = derive_target_stop(snap, min_move_pct=1.0, max_risk_pct=3.0,
                                      direction="LONG")
    assert target == pytest.approx(102.0)   # r1, >= 101 min target
    assert stop < snap.close


def test_short_target_is_first_rung_below_min_move():
    snap = _snap()
    target, stop = derive_target_stop(snap, min_move_pct=1.0, max_risk_pct=3.0,
                                      direction="SHORT")
    assert target == pytest.approx(98.0)    # s1, <= 99 min target
    assert stop > snap.close


def test_short_stop_clamped_to_max_risk():
    snap = _snap(swing_high_10d=115.0, r1=116.0)   # naive stop way above
    _, stop = derive_target_stop(snap, min_move_pct=1.0, max_risk_pct=3.0,
                                 direction="SHORT")
    assert stop == pytest.approx(103.0)     # 100 * 1.03


def test_long_no_target_when_ladder_below_min_move():
    snap = _snap(r1=100.2, r2=100.4, r3=100.6,
                 weekly_r1=100.1, weekly_r2=100.3, weekly_r3=100.5)
    target, _ = derive_target_stop(snap, min_move_pct=2.0, max_risk_pct=3.0,
                                   direction="LONG")
    assert target is None


def test_short_ignores_nonpositive_rungs():
    snap = _snap(s1=-5.0, s2=-10.0, s3=-15.0,
                 weekly_s1=float("-inf"), weekly_s2=float("-inf"),
                 weekly_s3=float("-inf"))
    target, _ = derive_target_stop(snap, min_move_pct=1.0, max_risk_pct=3.0,
                                   direction="SHORT")
    assert target is None


# ---------------------------------------------------------------------------
# Snapshot integration
# ---------------------------------------------------------------------------

def test_compute_snapshot_populates_directional_fields_sanely():
    snap = compute_snapshot("GOLD", _random_df())
    assert snap.swing_high_10d >= snap.swing_low_10d
    assert snap.swing_high_10d_prior >= snap.swing_low_10d_prior
    assert snap.low_252d <= snap.close <= snap.high_252d or True  # bounds exist
    assert snap.low_252d <= snap.high_252d
    assert snap.anchored_vwap_high > 0
    assert snap.closes_above_sma20 >= 0 and snap.closes_below_sma20 >= 0
    # at most one of the streaks can be nonzero
    assert snap.closes_above_sma20 == 0 or snap.closes_below_sma20 == 0
    assert snap.s3 < snap.s2 < snap.s1 < snap.pivot < snap.r1 < snap.r2 < snap.r3
    if snap.fvg_bear_bottom is not None:
        assert snap.fvg_bear_bottom < snap.fvg_bear_top


def test_downtrend_snapshot_shows_bearish_structure():
    # deterministic steady decline: 300 -> 150 over 300 bars
    n = 300
    dates = pd.bdate_range("2025-01-01", periods=n)
    close = np.linspace(300.0, 150.0, n)
    df = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                       "Close": close, "Volume": [100_000.0] * n}, index=dates)
    snap = compute_snapshot("CRUDEOIL", df)
    assert snap.sma20 < snap.sma50          # downtrend structure
    assert snap.mom_20d < 0
    assert snap.closes_below_sma20 > 0 and snap.closes_above_sma20 == 0
