"""Contract math: proxy->MCX conversion factors, tick rounding, directional
P&L, and margin/lot sizing — the futures-specific pieces everything else
depends on."""
import pandas as pd
import pytest

import config
from mcxbot import contracts


def _frame(prices, volume=1000.0):
    dates = pd.bdate_range("2026-01-01", periods=len(prices))
    return pd.DataFrame({
        "Open": prices, "High": [p * 1.01 for p in prices],
        "Low": [p * 0.99 for p in prices], "Close": prices,
        "Volume": [volume] * len(prices),
    }, index=dates)


# ---------------------------------------------------------------------------
# FUTURES conversion
# ---------------------------------------------------------------------------

def test_gold_conversion_usd_oz_to_inr_10g():
    # $2400/oz at Rs 84/$: 2400 * 84 * 10/31.1035 * 1.06 premium
    spec = config.COMMODITIES["GOLD"]
    df = _frame([2400.0] * 5)
    fx = pd.Series([84.0] * 5, index=df.index)
    out = contracts.convert_proxy_history(df, spec, fx)
    expected = 2400.0 * 84.0 * (10 / config.TROY_OZ_G) * 1.06
    assert out["Close"].iloc[-1] == pytest.approx(expected)
    assert expected == pytest.approx(68_688, rel=0.01)  # ballpark MCX gold Rs/10g


def test_crude_conversion_is_flat_usdinr():
    spec = config.COMMODITIES["CRUDEOIL"]
    df = _frame([70.0] * 5)
    fx = pd.Series([85.0] * 5, index=df.index)
    out = contracts.convert_proxy_history(df, spec, fx)
    assert out["Close"].iloc[-1] == pytest.approx(70.0 * 85.0)


def test_copper_conversion_usd_lb_to_inr_kg():
    spec = config.COMMODITIES["COPPER"]
    df = _frame([4.5] * 5)
    fx = pd.Series([84.0] * 5, index=df.index)
    out = contracts.convert_proxy_history(df, spec, fx)
    assert out["Close"].iloc[-1] == pytest.approx(4.5 * 84.0 * 2.20462)


def test_volume_passes_through_unconverted():
    spec = config.COMMODITIES["CRUDEOIL"]
    df = _frame([70.0] * 5, volume=333.0)
    fx = pd.Series([85.0] * 5, index=df.index)
    out = contracts.convert_proxy_history(df, spec, fx)
    assert out["Volume"].iloc[-1] == 333.0


def test_fx_gaps_are_forward_filled():
    spec = config.COMMODITIES["CRUDEOIL"]
    df = _frame([70.0] * 5)
    fx = pd.Series([85.0, None, None, 86.0, None], index=df.index, dtype=float)
    out = contracts.convert_proxy_history(df, spec, fx)
    assert out["Close"].iloc[1] == pytest.approx(70.0 * 85.0)   # ffilled
    assert out["Close"].iloc[4] == pytest.approx(70.0 * 86.0)   # ffilled from bar 3


# ---------------------------------------------------------------------------
# ETC_CALIBRATED conversion
# ---------------------------------------------------------------------------

def test_etc_calibration_pins_last_bar_and_preserves_returns():
    spec = config.COMMODITIES["ZINC"]
    df = _frame([10.0, 10.0, 11.0, 11.0, 12.0])   # +20% over the window
    fx = pd.Series([84.0] * 5, index=df.index)
    out = contracts.convert_proxy_history(df, spec, fx)
    assert out["Close"].iloc[-1] == pytest.approx(spec["ref_price_inr"])
    # % move preserved: first bar = ref * 10/12
    assert out["Close"].iloc[0] == pytest.approx(spec["ref_price_inr"] * 10 / 12)


# ---------------------------------------------------------------------------
# Lot economics
# ---------------------------------------------------------------------------

def test_margin_per_lot_goldm():
    spec = config.COMMODITIES["GOLD"]
    # Rs 75,000/10g * multiplier 10 = Rs 7.5L contract value; 8% margin = 60k
    assert contracts.contract_value(75_000, spec) == pytest.approx(750_000)
    assert contracts.margin_per_lot(75_000, spec) == pytest.approx(60_000)


def test_round_to_tick():
    gold = config.COMMODITIES["GOLD"]        # tick 1.0
    natgas = config.COMMODITIES["NATURALGAS"]  # tick 0.10
    assert contracts.round_to_tick(75_000.4, gold) == 75_000.0
    assert contracts.round_to_tick(75_000.6, gold) == 75_001.0
    assert contracts.round_to_tick(283.462, natgas) == pytest.approx(283.5)


def test_pnl_signs_long_and_short():
    spec = config.COMMODITIES["CRUDEOIL"]    # multiplier 10
    assert contracts.pnl(6000, 6100, 2, spec, "LONG") == pytest.approx(2000)
    assert contracts.pnl(6000, 6100, 2, spec, "SHORT") == pytest.approx(-2000)
    assert contracts.pnl(6000, 5900, 2, spec, "SHORT") == pytest.approx(2000)


def test_max_affordable_lots():
    spec = config.COMMODITIES["CRUDEOIL"]
    # margin/lot at 6000 = 6000*10*18% = 10,800
    assert contracts.max_affordable_lots(25_000, 6000, spec) == 2
    assert contracts.max_affordable_lots(10_000, 6000, spec) == 0
    assert contracts.max_affordable_lots(0, 6000, spec) == 0
