"""Phase 2 backtest gate: helper math, gate pass/fail logic on crafted trades,
and one end-to-end run of an EXPR spec through the real backtester engine."""
import numpy as np
import pandas as pd
import pytest

import config
from mcxbot import backtest, strategy_gate
from mcxbot.backtest import BTTrade


def _bt(pnl, exit_date="2026-01-01"):
    """Minimal BTTrade carrying just the fields the gate reads."""
    return BTTrade(
        channel="EXPR", commodity="GOLD", direction="LONG",
        entry_date="2025-12-01", entry_price=100.0, exit_date=exit_date,
        exit_price=100.0 + pnl, status="TARGET_HIT" if pnl > 0 else "STOPPED_OUT",
        bars_held=3, risk_pct=1.0, gross_pnl_pct=pnl, pnl_pct=pnl,
        r_multiple=pnl,
    )


# --------------------------------------------------------------- helpers
def test_profit_factor():
    assert strategy_gate._profit_factor([_bt(2), _bt(-1), _bt(1)]) == pytest.approx(3.0)
    assert strategy_gate._profit_factor([_bt(1), _bt(2)]) is None      # no losses
    assert strategy_gate._pf_effective(None) == 99.0


def test_windows_split():
    trades = [_bt(1) for _ in range(9)]
    w = strategy_gate._windows(trades, 3)
    assert len(w) == 3 and all(len(x) == 3 for x in w)


# --------------------------------------------------------------- gate logic
def _dated(pnls, start="2024-01-01"):
    dates = pd.date_range(start, periods=len(pnls), freq="7D")
    return [_bt(p, d.strftime("%Y-%m-%d")) for p, d in zip(pnls, dates)]


def test_gate_rejects_too_few_trades(monkeypatch):
    monkeypatch.setattr(strategy_gate, "simulate_spec", lambda *a, **k: _dated([1, -1, 2]))
    ok, stats = strategy_gate.passes_gate(
        {"entry_expr": "rsi > 50", "direction": "LONG"}, {})
    assert not ok and "too few trades" in stats["reason"]


def test_gate_accepts_robust_edge(monkeypatch):
    # winners spread across the whole span, held-out tail also profitable
    pnls = ([2, -1, 3, -1] * 5)          # 20 trades, PF 2.5, evenly good
    monkeypatch.setattr(strategy_gate, "simulate_spec", lambda *a, **k: _dated(pnls))
    ok, stats = strategy_gate.passes_gate(
        {"entry_expr": "rsi > 50 and close > sma20", "direction": "LONG"}, {})
    assert ok, stats
    assert stats["oos_trades"] >= 4 and stats["regime_windows_ok"] >= config.GATE_MIN_REGIME_WINDOWS


def test_gate_rejects_edge_that_dies_out_of_sample(monkeypatch):
    # great early, all losses in the held-out tail -> OOS fails
    pnls = [3, 2, 3, 2, 3, 2, 3, 2, 3, 2, 3, 2, -2, -3, -2, -3, -2, -3, -2, -3]
    monkeypatch.setattr(strategy_gate, "simulate_spec", lambda *a, **k: _dated(pnls))
    ok, stats = strategy_gate.passes_gate(
        {"entry_expr": "rsi > 50", "direction": "LONG"}, {})
    assert not ok and "OOS" in stats["reason"]


def test_gate_rejects_invalid_spec():
    ok, stats = strategy_gate.passes_gate(
        {"entry_expr": "__import__('os')", "direction": "LONG"}, {})
    assert not ok and "invalid spec" in stats["reason"]


# --------------------------------------------------------------- end-to-end
def _synthetic_history(n=360, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2023-01-02", periods=n, freq="B")
    trend = np.linspace(100, 160, n)
    wave = 6 * np.sin(np.linspace(0, 30, n))          # oscillation -> entries/exits
    close = trend + wave + rng.normal(0, 1.0, n)
    high = close + np.abs(rng.normal(0, 1.0, n)) + 0.5
    low = close - np.abs(rng.normal(0, 1.0, n)) - 0.5
    vol = rng.integers(800, 1600, n).astype(float)
    return pd.DataFrame({"Open": close, "High": high, "Low": low,
                         "Close": close, "Volume": vol}, index=idx)


def test_simulate_spec_runs_through_real_backtester():
    histories = {"GOLD": _synthetic_history()}
    spec = {"entry_expr": "close > sma20 and mom_5d > 0 and rsi > 50",
            "direction": "LONG", "min_reward_risk": 1.2}
    trades = strategy_gate.simulate_spec(spec, histories)
    assert isinstance(trades, list)
    # the oscillating uptrend should trigger at least one entry through the gate
    assert len(trades) >= 1
    assert all(t.channel == "EXPR" and t.direction == "LONG" for t in trades)
