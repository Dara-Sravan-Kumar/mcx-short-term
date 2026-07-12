"""Phase 1 safety + correctness: the AST interpreter must reject every unsafe
construct up front, evaluate valid expressions correctly, and swallow runtime
errors to False (never fire, never crash)."""
import pytest

from mcxbot import strategy_expr as sx
from mcxbot.indicators import Snapshot

_DEFAULTS = dict(
    commodity="GOLD", date="2026-07-10", close=100.0, high=101.0, low=99.0,
    rsi=55.0, macd=1.0, macd_signal=0.5, macd_hist=0.5, macd_hist_prev=0.2,
    macd_bullish_cross_recent=True, macd_bearish_cross_recent=False,
    macd_bearish_cross_today=False, macd_bullish_cross_today=True,
    sma20=98.0, sma50=95.0, closes_below_sma20=0, closes_above_sma20=3,
    mom_5d=2.0, mom_20d=5.0, vol_ratio=1.4, swing_low_10d=96.0,
    swing_low_10d_prior=96.5, swing_high_10d=102.0, swing_high_10d_prior=101.5,
    close_prev=99.5, cmf=0.1, cmf_prev=0.05, fvg_bull_bottom=97.0,
    fvg_bull_top=98.5, fvg_bear_bottom=None, fvg_bear_top=None,
    anchored_vwap=97.5, anchored_vwap_high=103.0, volume_poc=99.0,
    high_252d=105.0, low_252d=80.0, pivot=100.0, r1=101.0, r2=102.0, r3=103.0,
    s1=99.0, s2=98.0, s3=97.0, weekly_r1=104.0, weekly_r2=106.0, weekly_r3=108.0,
    weekly_s1=94.0, weekly_s2=92.0, weekly_s3=90.0,
)


def _snap(**overrides):
    return Snapshot(**{**_DEFAULTS, **overrides})


# --------------------------------------------------------------- safety
@pytest.mark.parametrize("expr", [
    "__import__('os').system('echo hi')",
    "open('secret.txt')",
    "close.__class__",
    "close.__class__.__bases__",
    "().__class__.__bases__",
    "close[0]",
    "[x for x in (1, 2)]",
    "(lambda: 1)()",
    "exec('x=1')",
    "eval('1+1')",
    "globals()",
    "close if close else exec('x')",   # exec still rejected inside conditional
    "unknown_field > 5",               # not on the whitelist
    "rsi = 5",                         # assignment isn't an expression
    "'a string'",                      # non-numeric constant
])
def test_validate_rejects_unsafe(expr):
    with pytest.raises(sx.ExprError):
        sx.validate_expr(expr)


def test_only_min_max_abs_callable():
    sx.validate_expr("abs(macd) > 0.1")
    sx.validate_expr("max(rsi, 50) > 40")
    sx.validate_expr("min(close, high) > s1")
    with pytest.raises(sx.ExprError):
        sx.validate_expr("round(rsi)")
    with pytest.raises(sx.ExprError):
        sx.validate_expr("sum(rsi)")


# --------------------------------------------------------------- correctness
def test_valid_expression_evaluates():
    s = _snap(rsi=60.0, close=100.0, sma20=98.0)
    assert sx.eval_expr("rsi > 55 and close > sma20", s) is True
    assert sx.eval_expr("rsi > 70 and close > sma20", s) is False


def test_boolean_and_arithmetic_and_calls():
    s = _snap(rsi=48.0, macd=-0.3, close=100.0, high_252d=105.0)
    assert sx.eval_expr("abs(macd) > 0.2", s) is True
    assert sx.eval_expr("45 <= rsi <= 68", s) is True          # chained compare
    assert sx.eval_expr("close > high_252d * 0.95", s) is True  # arithmetic (105*0.95=99.75)
    assert sx.eval_expr("macd_bullish_cross_recent and vol_ratio > 1.3", s) is True


def test_conditional_expression():
    s = _snap(rsi=60.0)
    assert sx.eval_expr("(rsi > 50) if vol_ratio > 1 else (rsi < 30)", s) is True


def test_none_field_is_swallowed_to_false():
    # bearish FVG is None here; touching it must not crash, just fail the gate
    s = _snap(fvg_bear_bottom=None, fvg_bear_top=None)
    assert sx.eval_expr("close < fvg_bear_top", s) is False


def test_div_by_zero_swallowed():
    s = _snap(vol_ratio=0.0)
    assert sx.eval_expr("close / vol_ratio > 1", s) is False


def test_whitelist_is_derived_from_snapshot():
    assert "rsi" in sx.INDICATOR_FIELDS and "anchored_vwap_high" in sx.INDICATOR_FIELDS
    assert "commodity" not in sx.INDICATOR_FIELDS  # identity fields excluded
    assert "date" not in sx.INDICATOR_FIELDS


# --------------------------------------------------------------- spec validation
def test_validate_spec_ok_and_bad():
    sx.validate_spec({"entry_expr": "rsi > 55 and close > sma20", "direction": "LONG"})
    with pytest.raises(sx.ExprError):
        sx.validate_spec({"entry_expr": "rsi > 55", "direction": "SIDEWAYS"})
    with pytest.raises(sx.ExprError):
        sx.validate_spec({"direction": "LONG"})  # missing entry_expr
    with pytest.raises(sx.ExprError):
        sx.validate_spec({"entry_expr": "os.system('x')", "direction": "LONG"})


def test_is_expressible():
    ok, reason = sx.is_expressible("rsi > 55 and cmf > 0.05")
    assert ok and reason == ""
    ok, reason = sx.is_expressible("cot_net_long > 0")   # needs indicator we lack
    assert not ok and "cot_net_long" in reason
