"""Directional exit engine: mirrored stop/target/setup-broken, expiry."""
import pandas as pd
import pytest

from mcxbot import db, exits
from mcxbot.indicators import Snapshot


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def _snap(**overrides) -> Snapshot:
    base = dict(
        commodity="GOLD", date="2026-07-09", close=100.0, high=101.0, low=99.0,
        rsi=55.0, macd=0.5, macd_signal=0.3, macd_hist=0.2, macd_hist_prev=0.1,
        macd_bullish_cross_recent=False, macd_bearish_cross_recent=False,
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
        s1=98.0, s2=96.0, s3=94.0,
        weekly_r1=103.0, weekly_r2=105.0, weekly_r3=107.0,
        weekly_s1=97.5, weekly_s2=95.5, weekly_s3=93.5,
    )
    base.update(overrides)
    return Snapshot(**base)


def _insert_pick(conn, direction="LONG", entry=100.0, target=105.0, stop=97.0,
                 entry_date="2026-07-01", channel="TECHNICAL_seed"):
    return db.insert_pick(conn, {
        "commodity": "GOLD", "direction": direction, "trade_symbol": "GOLDM",
        "entry_date": entry_date, "entry_price": entry, "target_price": target,
        "stop_price": stop, "channel": channel, "rationale": "t",
    })


def _run(conn, snap, sentiments=None, date="2026-07-09"):
    return exits.evaluate_active_picks(conn, {"GOLD": snap}, {},
                                       sentiments or {}, date, [])


def test_long_stop_hit_on_low(conn):
    _insert_pick(conn, "LONG", stop=97.0)
    closed = _run(conn, _snap(low=96.5))
    assert closed[0]["status"] == "STOPPED_OUT"
    assert closed[0]["exit_price"] == 97.0
    assert closed[0]["pnl_pct"] < 0


def test_excursion_tracked_across_runs_long(conn):
    # LONG entered at 100: MAE follows the lowest low, MFE the highest high,
    # accumulating across runs until the trade closes.
    pid = _insert_pick(conn, "LONG", entry=100.0, target=130.0, stop=90.0)
    _run(conn, _snap(low=98.0, high=104.0))     # favorable to +4, adverse to -2
    _run(conn, _snap(low=95.0, high=102.0))     # deeper adverse to -5
    row = dict(conn.execute("SELECT mae_price, mfe_price FROM picks WHERE id=?",
                            (pid,)).fetchone())
    assert row["mae_price"] == 95.0 and row["mfe_price"] == 104.0


def test_excursion_tracked_short(conn):
    # SHORT entered at 100: adverse = highest high, favorable = lowest low.
    # closes_above_sma20=0 keeps the short from tripping the setup-broken exit.
    pid = _insert_pick(conn, "SHORT", entry=100.0, target=70.0, stop=110.0)
    _run(conn, _snap(low=97.0, high=103.0, closes_above_sma20=0))
    _run(conn, _snap(low=99.0, high=106.0, closes_above_sma20=0))
    row = dict(conn.execute("SELECT mae_price, mfe_price FROM picks WHERE id=?",
                            (pid,)).fetchone())
    assert row["mae_price"] == 106.0 and row["mfe_price"] == 97.0


def test_short_stop_hit_on_high(conn):
    _insert_pick(conn, "SHORT", entry=100.0, target=95.0, stop=103.0)
    closed = _run(conn, _snap(high=103.5))
    assert closed[0]["status"] == "STOPPED_OUT"
    assert closed[0]["pnl_pct"] < 0            # short losing when price rises


def test_short_target_hit_on_low(conn):
    _insert_pick(conn, "SHORT", entry=100.0, target=95.0, stop=103.0)
    closed = _run(conn, _snap(low=94.5, high=100.5))
    assert closed[0]["status"] == "TARGET_HIT"
    assert closed[0]["exit_price"] == 95.0
    assert closed[0]["pnl_pct"] == pytest.approx(5.0)


def test_stop_checked_before_target_same_bar(conn):
    _insert_pick(conn, "LONG", target=101.0, stop=97.0)
    closed = _run(conn, _snap(low=96.0, high=102.0))
    assert closed[0]["status"] == "STOPPED_OUT"


def test_short_setup_broken_by_closes_above_sma20(conn):
    _insert_pick(conn, "SHORT", entry=100.0, target=90.0, stop=110.0)
    closed = _run(conn, _snap(closes_above_sma20=2, closes_below_sma20=0))
    assert closed[0]["status"] == "SETUP_BROKEN"
    assert "above SMA20" in closed[0]["exit_reason"]


def test_short_setup_broken_by_bullish_sentiment(conn):
    _insert_pick(conn, "SHORT", entry=100.0, target=90.0, stop=110.0)
    closed = _run(conn, _snap(closes_above_sma20=0),
                  sentiments={"GOLD": {"score": 0.6}})
    assert closed[0]["status"] == "SETUP_BROKEN"
    assert "against short" in closed[0]["exit_reason"]


def test_long_setup_broken_by_bearish_sentiment(conn):
    _insert_pick(conn, "LONG", target=110.0, stop=90.0)
    closed = _run(conn, _snap(), sentiments={"GOLD": {"score": -0.6}})
    assert closed[0]["status"] == "SETUP_BROKEN"


def test_same_day_pick_untouched(conn):
    _insert_pick(conn, "LONG", entry_date="2026-07-09", stop=97.0)
    closed = _run(conn, _snap(low=90.0))
    assert closed == []


def test_expiry_after_max_holding_days(conn):
    _insert_pick(conn, "LONG", entry_date="2026-06-01", target=200.0, stop=50.0)
    dates = pd.bdate_range("2026-06-01", periods=15)
    hist = pd.DataFrame({"Close": range(15)}, index=dates)
    closed = exits.evaluate_active_picks(
        conn, {"GOLD": _snap(closes_above_sma20=1, closes_below_sma20=0)},
        {"GOLD": hist}, {}, "2026-07-09", [])
    assert closed[0]["status"] == "EXPIRED"


def test_pnl_sign_short_profit(conn):
    _insert_pick(conn, "SHORT", entry=100.0, target=95.0, stop=103.0)
    closed = _run(conn, _snap(low=94.0, high=100.0))
    assert closed[0]["pnl_pct"] > 0
