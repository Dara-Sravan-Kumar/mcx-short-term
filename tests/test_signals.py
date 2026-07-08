"""Directional signal gates, sentiment vetoes, and the bidirectional NEWS
channel — synthetic snapshots, in-memory sqlite."""
import pytest

import config
from mcxbot import db, signals
from mcxbot.indicators import Snapshot


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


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
        pivot=99.5, r1=102.0, r2=104.0, r3=106.0,
        s1=99.0, s2=96.0, s3=94.0,   # tight stop: 1% risk vs 2% move -> R:R 2.0
        weekly_r1=103.0, weekly_r2=105.0, weekly_r3=107.0,
        weekly_s1=97.5, weekly_s2=95.5, weekly_s3=93.5,
    )
    base.update(overrides)
    return Snapshot(**base)


def _bearish_snap(**overrides) -> Snapshot:
    """Mirror-image downtrend snapshot around close=100."""
    base = dict(
        macd=-0.5, macd_signal=-0.3, macd_hist=-0.2, macd_hist_prev=-0.1,
        macd_bullish_cross_recent=False, macd_bearish_cross_recent=True,
        sma20=102.0, sma50=105.0, closes_below_sma20=5, closes_above_sma20=0,
        mom_5d=-1.0, mom_20d=-4.0, rsi=45.0, pivot=100.5, close_prev=100.5,
        cmf=-0.1, cmf_prev=-0.05,
        r1=101.0, s1=98.0,   # tight short stop: 1% risk vs 2% move to s1 -> R:R 2.0
    )
    base.update(overrides)
    return _snap(**base)


DEFAULTS = {"rsi_entry_min": 45.0, "rsi_entry_max": 68.0, "min_reward_risk": 1.5,
            "_toggles": []}


# ---------------------------------------------------------------------------
# TECHNICAL gate, both directions
# ---------------------------------------------------------------------------

def test_technical_long_gate():
    assert signals._passes_technicals(_snap(), DEFAULTS, {}, "LONG")
    assert not signals._passes_technicals(_bearish_snap(), DEFAULTS, {}, "LONG")


def test_technical_short_gate_mirrors():
    # short RSI window is 100-68 .. 100-45 = 32..55; rsi 45 qualifies
    assert signals._passes_technicals(_bearish_snap(), DEFAULTS, {}, "SHORT")
    assert not signals._passes_technicals(_snap(), DEFAULTS, {}, "SHORT")


def test_technical_short_rejects_overheated_rsi():
    assert not signals._passes_technicals(_bearish_snap(rsi=60.0), DEFAULTS, {}, "SHORT")


# ---------------------------------------------------------------------------
# Directional sentiment veto
# ---------------------------------------------------------------------------

def test_sentiment_veto_directions():
    assert signals._sentiment_allows(0.0, "LONG")
    assert not signals._sentiment_allows(-0.3, "LONG")
    assert signals._sentiment_allows(0.0, "SHORT")
    assert not signals._sentiment_allows(0.3, "SHORT")


# ---------------------------------------------------------------------------
# Other channel gates: short mirrors
# ---------------------------------------------------------------------------

def test_liquidity_sweep_short():
    params = {"reversal_strength_min": 0.5, "min_reward_risk": 1.5, "_toggles": []}
    # swept above prior high 103 (high 104) then closed back low (100.5 of 99.5-104)
    s = _bearish_snap(high=104.0, low=99.5, close=100.5,
                      swing_high_10d_prior=103.0)
    assert signals._passes_liquidity_sweep(s, params, {}, "SHORT")
    # closed above the swept level -> no rejection
    s2 = _bearish_snap(high=104.0, low=99.5, close=103.5,
                       swing_high_10d_prior=103.0)
    assert not signals._passes_liquidity_sweep(s2, params, {}, "SHORT")


def test_fvg_short_requires_bear_gap_retest():
    params = {"min_reward_risk": 1.5, "_toggles": []}
    s = _bearish_snap(fvg_bear_bottom=101.0, fvg_bear_top=103.0, high=102.0,
                      close=100.0)
    assert signals._passes_fvg(s, params, {}, "SHORT")
    s2 = _bearish_snap(fvg_bear_bottom=None, fvg_bear_top=None)
    assert not signals._passes_fvg(s2, params, {}, "SHORT")


def test_breakout_52w_short_at_lows():
    params = {"tolerance_pct": 1.5, "min_vol_ratio": 1.3, "_toggles": []}
    s = _bearish_snap(close=90.5, low_252d=90.0, vol_ratio=1.5)
    assert signals._passes_breakout_52w(s, params, {}, "SHORT")
    s2 = _bearish_snap(close=95.0, low_252d=90.0, vol_ratio=1.5)
    assert not signals._passes_breakout_52w(s2, params, {}, "SHORT")


# ---------------------------------------------------------------------------
# Direction-aware toggles
# ---------------------------------------------------------------------------

def test_toggle_order_flow_confirms():
    ctx = {}
    assert signals._toggle_order_flow_confirms(_snap(cmf=0.1), ctx, "LONG")
    assert not signals._toggle_order_flow_confirms(_snap(cmf=-0.1), ctx, "LONG")
    assert signals._toggle_order_flow_confirms(_snap(cmf=-0.1), ctx, "SHORT")


def test_toggle_macro_tailwind():
    up = {"macro": {"dxy_regime": "UPTREND"}}
    down = {"macro": {"dxy_regime": "DOWNTREND"}}
    unknown = {"macro": {}}
    assert not signals._toggle_macro_tailwind(_snap(), up, "LONG")
    assert signals._toggle_macro_tailwind(_snap(), up, "SHORT")
    assert not signals._toggle_macro_tailwind(_snap(), down, "SHORT")
    assert signals._toggle_macro_tailwind(_snap(), unknown, "LONG")


def test_toggle_event_catalyst():
    ctx = signals.build_toggle_context(events=[
        {"commodity": "GOLD", "direction_hint": "BULLISH"},
    ])
    assert signals._toggle_event_catalyst(_snap(), ctx, "LONG")
    assert not signals._toggle_event_catalyst(_snap(), ctx, "SHORT")
    assert not signals._toggle_event_catalyst(_snap(commodity="COPPER"), ctx, "LONG")


# ---------------------------------------------------------------------------
# Channel scan end-to-end (inserts picks, claims commodities)
# ---------------------------------------------------------------------------

def test_scan_channel_inserts_long_pick(conn):
    snaps = {"GOLD": _snap()}
    sents = {"GOLD": {"score": 0.3, "confidence": 0.6}}
    picks = signals.scan_channel_picks(conn, "TECHNICAL", snaps, sents,
                                       "2026-07-08", signals.build_toggle_context())
    assert len(picks) == 1
    assert picks[0]["direction"] == "LONG"
    assert picks[0]["trade_symbol"] == "GOLDM"
    assert picks[0]["target_price"] > picks[0]["entry_price"] > picks[0]["stop_price"]


def test_scan_channel_inserts_short_pick(conn):
    snaps = {"CRUDEOIL": _bearish_snap(commodity="CRUDEOIL")}
    sents = {"CRUDEOIL": {"score": -0.3, "confidence": 0.6}}
    picks = signals.scan_channel_picks(conn, "TECHNICAL", snaps, sents,
                                       "2026-07-08", signals.build_toggle_context())
    assert len(picks) == 1
    assert picks[0]["direction"] == "SHORT"
    assert picks[0]["target_price"] < picks[0]["entry_price"] < picks[0]["stop_price"]


def test_active_commodity_not_repicked(conn):
    snaps = {"GOLD": _snap()}
    sents = {"GOLD": {"score": 0.3, "confidence": 0.6}}
    ctx = signals.build_toggle_context()
    first = signals.scan_channel_picks(conn, "TECHNICAL", snaps, sents,
                                       "2026-07-08", ctx)
    second = signals.scan_channel_picks(conn, "TECHNICAL", snaps, sents,
                                        "2026-07-08", ctx)
    assert len(first) == 1 and len(second) == 0


# ---------------------------------------------------------------------------
# NEWS channel: bidirectional
# ---------------------------------------------------------------------------

def test_news_channel_long_on_bullish_catalyst(conn):
    snaps = {"GOLD": _snap()}
    sents = {"GOLD": {"score": 0.7, "confidence": 0.8,
                      "summary": "central bank buying accelerates"}}
    picks = signals.scan_news_picks(conn, snaps, sents, "2026-07-08")
    assert len(picks) == 1
    assert picks[0]["direction"] == "LONG"
    assert picks[0]["channel"] == "NEWS"


def test_news_channel_short_on_bearish_catalyst(conn):
    snaps = {"CRUDEOIL": _bearish_snap(commodity="CRUDEOIL")}
    sents = {"CRUDEOIL": {"score": -0.7, "confidence": 0.8,
                          "summary": "OPEC+ raises output beyond expectations"}}
    picks = signals.scan_news_picks(conn, snaps, sents, "2026-07-08")
    assert len(picks) == 1
    assert picks[0]["direction"] == "SHORT"


def test_news_channel_ignores_weak_sentiment(conn):
    snaps = {"GOLD": _snap()}
    sents = {"GOLD": {"score": 0.3, "confidence": 0.8, "summary": "meh"}}
    assert signals.scan_news_picks(conn, snaps, sents, "2026-07-08") == []
