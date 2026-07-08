"""Technical indicators & pivot levels — pure pandas/numpy, no TA-Lib.

Ported from stockbot/indicators.py with SHORT-side mirrors added (swing highs,
252d low, bearish FVG, high-anchored VWAP, support pivots) and a directional
derive_target_stop. Some fields (cmf, fvg_*, anchored_vwap*, volume_poc) are
DAILY-BAR PROXIES for concepts that normally need intraday/tick data —
documented approximations, not attempts to fake real intraday indicators.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class Snapshot:
    """Latest-bar technical snapshot for one commodity."""
    commodity: str
    date: str
    close: float
    high: float
    low: float
    rsi: float
    macd: float
    macd_signal: float
    macd_hist: float
    macd_hist_prev: float
    macd_bullish_cross_recent: bool
    macd_bearish_cross_recent: bool
    macd_bearish_cross_today: bool
    macd_bullish_cross_today: bool
    sma20: float
    sma50: float
    closes_below_sma20: int          # consecutive closes below SMA20 (incl. today)
    closes_above_sma20: int          # consecutive closes above SMA20 (incl. today)
    mom_5d: float                    # % return over 5 bars
    mom_20d: float
    vol_ratio: float                 # today's volume / 20d avg volume
    swing_low_10d: float
    swing_low_10d_prior: float       # 10-bar low EXCLUDING today
    swing_high_10d: float
    swing_high_10d_prior: float      # 10-bar high EXCLUDING today
    close_prev: float
    # daily-bar proxies — see module docstring
    cmf: float                       # Chaikin Money Flow (20d)
    cmf_prev: float                  # CMF 5 bars ago, for rising/falling checks
    fvg_bull_bottom: float | None    # most recent bullish FVG zone (None if none)
    fvg_bull_top: float | None
    fvg_bear_bottom: float | None    # most recent bearish FVG zone (None if none)
    fvg_bear_top: float | None
    anchored_vwap: float             # VWAP anchored to 60-bar swing LOW (long side)
    anchored_vwap_high: float        # VWAP anchored to 60-bar swing HIGH (short side)
    volume_poc: float                # 60-bar volume-weighted price histogram peak
    high_252d: float                 # 52-week rolling high
    low_252d: float                  # 52-week rolling low
    # daily pivots (from prior day's H/L/C)
    pivot: float
    r1: float
    r2: float
    r3: float
    s1: float
    s2: float
    s3: float
    # weekly pivots (from prior completed week; inf/-inf when unavailable)
    weekly_r1: float
    weekly_r2: float
    weekly_r3: float
    weekly_s1: float
    weekly_s2: float
    weekly_s3: float


def rsi_wilder(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    return rsi.fillna(100.0)  # all-gain streak -> RSI 100


def macd_lines(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    macd = ema_fast - ema_slow
    sig = macd.ewm(span=signal, adjust=False).mean()
    return macd, sig, macd - sig


def classic_pivots(h: float, l: float, c: float) -> dict[str, float]:
    p = (h + l + c) / 3
    return {
        "pivot": p,
        "r1": 2 * p - l,
        "s1": 2 * p - h,
        "r2": p + (h - l),
        "s2": p - (h - l),
        "r3": h + 2 * (p - l),
        "s3": l - 2 * (h - p),
    }


def chaikin_money_flow(close: pd.Series, high: pd.Series, low: pd.Series,
                       volume: pd.Series, period: int = 20) -> pd.Series:
    """Order-flow proxy: buying/selling pressure from where each bar's close
    sits within its range, weighted by volume."""
    mf_mult = ((close - low) - (high - close)) / (high - low).replace(0, np.nan)
    mf_vol = mf_mult * volume
    return (mf_vol.rolling(period).sum() / volume.rolling(period).sum()).fillna(0.0)


def find_bullish_fvg(high: pd.Series, low: pd.Series,
                     lookback: int = 15) -> tuple[float | None, float | None]:
    """Most recent 3-candle bullish Fair Value Gap (high[i-2] < low[i]) within
    the lookback window. Returns (gap_bottom, gap_top) or (None, None)."""
    n = len(high)
    start = max(2, n - lookback)
    for i in range(n - 1, start - 1, -1):
        gap_bottom, gap_top = float(high.iloc[i - 2]), float(low.iloc[i])
        if gap_bottom < gap_top:
            return gap_bottom, gap_top
    return None, None


def find_bearish_fvg(high: pd.Series, low: pd.Series,
                     lookback: int = 15) -> tuple[float | None, float | None]:
    """Mirror of find_bullish_fvg: 3-candle bearish gap (low[i-2] > high[i]).
    Returns (gap_bottom, gap_top) = (high[i], low[i-2]) or (None, None)."""
    n = len(high)
    start = max(2, n - lookback)
    for i in range(n - 1, start - 1, -1):
        gap_bottom, gap_top = float(high.iloc[i]), float(low.iloc[i - 2])
        if gap_bottom < gap_top:
            return gap_bottom, gap_top
    return None, None


def anchored_vwap(df: pd.DataFrame, lookback: int = 60,
                  anchor: str = "low") -> float:
    """VWAP anchored to the lowest-low (anchor='low', long side) or
    highest-high (anchor='high', short side) bar in the lookback window."""
    window = df.iloc[-lookback:] if len(df) >= lookback else df
    if anchor == "low":
        anchor_pos = df.index.get_loc(window["Low"].idxmin())
    else:
        anchor_pos = df.index.get_loc(window["High"].idxmax())
    segment = df.iloc[anchor_pos:]
    typical = (segment["High"] + segment["Low"] + segment["Close"]) / 3
    cum_vol = float(segment["Volume"].sum())
    if cum_vol <= 0:
        return float(segment["Close"].iloc[-1])
    return float((typical * segment["Volume"]).sum() / cum_vol)


def volume_poc(df: pd.DataFrame, lookback: int = 60, bins: int = 20) -> float:
    """Point-of-Control proxy: the price bin with the most volume over the
    lookback window (daily-bar approximation)."""
    window = df.iloc[-lookback:] if len(df) >= lookback else df
    typical = (window["High"] + window["Low"] + window["Close"]) / 3
    vol = window["Volume"].to_numpy()
    lo, hi = float(typical.min()), float(typical.max())
    if hi <= lo:
        return float(typical.iloc[-1])
    edges = np.linspace(lo, hi, bins + 1)
    bin_idx = np.clip(np.digitize(typical.to_numpy(), edges) - 1, 0, bins - 1)
    vol_by_bin = np.zeros(bins)
    np.add.at(vol_by_bin, bin_idx, vol)
    poc_bin = int(np.argmax(vol_by_bin))
    return float((edges[poc_bin] + edges[poc_bin + 1]) / 2)


def _consecutive(mask: pd.Series) -> int:
    """Consecutive True values counting back from the latest bar."""
    count = 0
    for b in mask.iloc[::-1]:
        if b:
            count += 1
        else:
            break
    return count


def compute_snapshot(commodity: str, df: pd.DataFrame,
                     cross_lookback: int = 3) -> Snapshot:
    """Compute the latest-bar snapshot. df must have >= 60 daily bars."""
    close, high, low, vol = df["Close"], df["High"], df["Low"], df["Volume"]

    rsi = rsi_wilder(close)
    macd, sig, hist = macd_lines(close)

    sma20 = close.rolling(20).mean()
    sma50 = close.rolling(50).mean()

    consec_below = _consecutive(close < sma20)
    consec_above = _consecutive(close > sma20)

    # MACD crossovers, both directions
    above = macd > sig
    bull_cross = above & ~above.shift(1, fill_value=False)
    bear_cross = ~above & above.shift(1, fill_value=False)
    bull_recent = bool(bull_cross.iloc[-cross_lookback:].any())
    bear_recent = bool(bear_cross.iloc[-cross_lookback:].any())
    bear_cross_today = bool((~above.iloc[-1]) and above.iloc[-2])
    bull_cross_today = bool(above.iloc[-1] and (~above.iloc[-2]))

    # daily pivots from the PRIOR day's bar
    prev = df.iloc[-2]
    piv = classic_pivots(float(prev["High"]), float(prev["Low"]), float(prev["Close"]))

    # weekly pivots from the prior completed week
    weekly = df.resample("W-FRI").agg({"High": "max", "Low": "min", "Close": "last"}).dropna()
    if len(weekly) >= 2:
        pw = weekly.iloc[-2]
        wpiv = classic_pivots(float(pw["High"]), float(pw["Low"]), float(pw["Close"]))
        weekly_r1, weekly_r2, weekly_r3 = wpiv["r1"], wpiv["r2"], wpiv["r3"]
        weekly_s1, weekly_s2, weekly_s3 = wpiv["s1"], wpiv["s2"], wpiv["s3"]
    else:
        weekly_r1 = weekly_r2 = weekly_r3 = float("inf")
        weekly_s1 = weekly_s2 = weekly_s3 = float("-inf")

    avg_vol20 = float(vol.rolling(20).mean().iloc[-1])
    vol_ratio = float(vol.iloc[-1]) / avg_vol20 if avg_vol20 > 0 else 0.0

    cmf_series = chaikin_money_flow(close, high, low, vol)
    fvg_bull_bottom, fvg_bull_top = find_bullish_fvg(high, low)
    fvg_bear_bottom, fvg_bear_top = find_bearish_fvg(high, low)

    return Snapshot(
        commodity=commodity,
        date=df.index[-1].strftime("%Y-%m-%d"),
        close=float(close.iloc[-1]),
        high=float(high.iloc[-1]),
        low=float(low.iloc[-1]),
        rsi=float(rsi.iloc[-1]),
        macd=float(macd.iloc[-1]),
        macd_signal=float(sig.iloc[-1]),
        macd_hist=float(hist.iloc[-1]),
        macd_hist_prev=float(hist.iloc[-2]),
        macd_bullish_cross_recent=bull_recent,
        macd_bearish_cross_recent=bear_recent,
        macd_bearish_cross_today=bear_cross_today,
        macd_bullish_cross_today=bull_cross_today,
        sma20=float(sma20.iloc[-1]),
        sma50=float(sma50.iloc[-1]),
        closes_below_sma20=consec_below,
        closes_above_sma20=consec_above,
        mom_5d=float((close.iloc[-1] / close.iloc[-6] - 1) * 100),
        mom_20d=float((close.iloc[-1] / close.iloc[-21] - 1) * 100),
        vol_ratio=vol_ratio,
        swing_low_10d=float(low.iloc[-10:].min()),
        swing_low_10d_prior=float(low.iloc[-11:-1].min()),
        swing_high_10d=float(high.iloc[-10:].max()),
        swing_high_10d_prior=float(high.iloc[-11:-1].max()),
        close_prev=float(close.iloc[-2]),
        cmf=float(cmf_series.iloc[-1]),
        cmf_prev=float(cmf_series.iloc[-6]),
        fvg_bull_bottom=fvg_bull_bottom,
        fvg_bull_top=fvg_bull_top,
        fvg_bear_bottom=fvg_bear_bottom,
        fvg_bear_top=fvg_bear_top,
        anchored_vwap=anchored_vwap(df, anchor="low"),
        anchored_vwap_high=anchored_vwap(df, anchor="high"),
        volume_poc=volume_poc(df),
        high_252d=float(high.rolling(252, min_periods=1).max().iloc[-1]),
        low_252d=float(low.rolling(252, min_periods=1).min().iloc[-1]),
        **piv,
        weekly_r1=weekly_r1,
        weekly_r2=weekly_r2,
        weekly_r3=weekly_r3,
        weekly_s1=weekly_s1,
        weekly_s2=weekly_s2,
        weekly_s3=weekly_s3,
    )


def derive_target_stop(snap: Snapshot, min_move_pct: float, max_risk_pct: float,
                       direction: str = "LONG") -> tuple[float | None, float]:
    """Directional pivot-ladder target and swing/pivot stop.

    LONG:  target = nearest rung of sorted (daily R1-R3 + weekly R1-R3) at
           least min_move_pct ABOVE entry; stop = max(S1, 10d swing low*0.995),
           clamped to max_risk_pct below entry.
    SHORT: target = nearest rung of sorted (daily S1-S3 + weekly S1-S3) at
           least min_move_pct BELOW entry; stop = min(R1, 10d swing high*1.005),
           clamped to max_risk_pct above entry.

    Returns (None, stop) when no rung offers enough move.
    """
    entry = snap.close
    if direction == "LONG":
        min_target = entry * (1 + min_move_pct / 100)
        ladder = sorted(
            lvl for lvl in (snap.r1, snap.r2, snap.r3,
                            snap.weekly_r1, snap.weekly_r2, snap.weekly_r3)
            if lvl != float("inf")
        )
        target = next((lvl for lvl in ladder if lvl >= min_target), None)

        stop = max(snap.s1, snap.swing_low_10d * 0.995)
        if stop >= entry:
            stop = entry * (1 - max_risk_pct / 100)
        risk_pct = (entry - stop) / entry * 100
        if risk_pct > max_risk_pct:
            stop = entry * (1 - max_risk_pct / 100)
    else:
        min_target = entry * (1 - min_move_pct / 100)
        ladder = sorted(
            (lvl for lvl in (snap.s1, snap.s2, snap.s3,
                             snap.weekly_s1, snap.weekly_s2, snap.weekly_s3)
             if lvl != float("-inf")),
            reverse=True,
        )
        target = next((lvl for lvl in ladder if 0 < lvl <= min_target), None)

        stop = min(snap.r1, snap.swing_high_10d * 1.005)
        if stop <= entry:
            stop = entry * (1 + max_risk_pct / 100)
        risk_pct = (stop - entry) / entry * 100
        if risk_pct > max_risk_pct:
            stop = entry * (1 + max_risk_pct / 100)

    return (float(target) if target is not None else None), float(stop)
