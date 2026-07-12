"""Phase 2 — the backtest gate (the overfitting defense).

A candidate EXPR spec goes live ONLY if it clears, on the bot's REAL historical
bars and through the SAME simulation engine as the fleet backtester:
  1. enough trades to trust the number (GATE_MIN_TRADES), and
  2. an OUT-OF-SAMPLE profit factor > GATE_MIN_PROFIT_FACTOR on the held-out
     tail (the most recent GATE_VALIDATION_FRACTION of trades), and
  3. a REGIME-ROBUSTNESS check — the edge must hold (PF >= threshold) in at
     least GATE_MIN_REGIME_WINDOWS non-overlapping sub-periods, so a strategy
     that only worked in one window (e.g. the 2023-26 metals bull) is rejected.

Discovery/mixing only PROPOSE; this gate + live paper trading are the judges.

Caveat (small-universe reality): with ~7 tradeable commodities and limited mini
history, held-out samples are small and PF on a handful of trades is noisy. The
gate is a filter, not proof — paper forward-testing remains the real arbiter.
"""
from __future__ import annotations

import json

import config
from mcxbot import backtest, strategy_expr

_RISK_FRAC = config.PAPER_RISK_PCT_PER_TRADE / 100.0


def build_snaps_cache(histories: dict) -> dict:
    """Precompute per-bar snapshots once per commodity so many candidate specs
    can be gated in a run without recomputing (the expensive step)."""
    cache = {}
    start = config.MIN_HISTORY_BARS
    for commodity, df in histories.items():
        if df is None or len(df) < config.MIN_HISTORY_BARS:
            continue
        cache[commodity] = backtest.snapshots_over_time(commodity, df, start)
    return cache


def _profit_factor(trades) -> float | None:
    gains = sum(t.pnl_pct for t in trades if t.pnl_pct > 0)
    losses = -sum(t.pnl_pct for t in trades if t.pnl_pct < 0)
    if losses <= 0:
        return None                     # no losing trades yet
    return gains / losses


def _pf_effective(pf: float | None) -> float:
    return 99.0 if pf is None else pf   # no-loss = generous but finite


def simulate_spec(spec: dict, histories: dict, snaps_cache: dict | None = None) -> list:
    """Run one EXPR spec across every commodity history; trades sorted by exit."""
    from mcxbot import strategy_engine
    params = strategy_engine.resolve_params("EXPR", json.dumps(spec))
    cost_pct = backtest.round_trip_cost_pct()
    snaps_cache = snaps_cache if snaps_cache is not None else build_snaps_cache(histories)
    trades = []
    for commodity, df in histories.items():
        snaps = snaps_cache.get(commodity)
        if snaps is None:
            continue
        trades += backtest.simulate_channel_commodity(
            commodity, df, "EXPR", params, snaps, cost_pct)
    trades.sort(key=lambda t: t.exit_date)
    return trades


def _windows(trades: list, n: int) -> list:
    """Split time-ordered trades into n contiguous equal-count windows."""
    if n <= 1 or len(trades) < n:
        return [trades]
    size = len(trades) / n
    return [trades[round(i * size): round((i + 1) * size)] for i in range(n)]


def passes_gate(spec: dict, histories: dict, snaps_cache: dict | None = None,
                warnings: list | None = None) -> tuple[bool, dict]:
    """Return (passed, stats). Never raises — an invalid spec fails the gate."""
    warnings = warnings if warnings is not None else []
    try:
        strategy_expr.validate_spec(spec)
    except strategy_expr.ExprError as exc:
        return False, {"passed": False, "reason": f"invalid spec: {exc}", "trades": 0}

    trades = simulate_spec(spec, histories, snaps_cache)
    n = len(trades)
    stats = {
        "trades": n,
        "profit_factor": _profit_factor(trades),
        "oos_profit_factor": None,
        "oos_trades": 0,
        "regime_windows_ok": 0,
        "passed": False,
        "reason": "",
    }
    if n < config.GATE_MIN_TRADES:
        stats["reason"] = f"too few trades ({n} < {config.GATE_MIN_TRADES})"
        return False, stats

    # (2) out-of-sample: held-out tail
    cut = int(round(n * (1 - config.GATE_VALIDATION_FRACTION)))
    validation = trades[cut:]
    min_val = max(4, config.GATE_MIN_TRADES // 3)
    oos_pf = _profit_factor(validation)
    stats["oos_profit_factor"] = oos_pf
    stats["oos_trades"] = len(validation)
    oos_ok = (len(validation) >= min_val
              and _pf_effective(oos_pf) >= config.GATE_MIN_PROFIT_FACTOR)

    # (3) regime robustness across non-overlapping windows
    n_windows = max(config.GATE_MIN_REGIME_WINDOWS, 3)
    good = 0
    for w in _windows(trades, n_windows):
        if not w:
            continue
        if _pf_effective(_profit_factor(w)) >= config.GATE_REGIME_MIN_PROFIT_FACTOR:
            good += 1
    stats["regime_windows_ok"] = good
    regime_ok = good >= config.GATE_MIN_REGIME_WINDOWS

    passed = bool(oos_ok and regime_ok)
    stats["passed"] = passed
    if not passed:
        why = []
        if not oos_ok:
            why.append(f"OOS PF {_pf_effective(oos_pf):.2f} on {len(validation)} "
                       f"trades < {config.GATE_MIN_PROFIT_FACTOR}")
        if not regime_ok:
            why.append(f"only {good}/{n_windows} regime windows profitable "
                       f"(need {config.GATE_MIN_REGIME_WINDOWS})")
        stats["reason"] = "; ".join(why)
    else:
        stats["reason"] = (f"OOS PF {_pf_effective(oos_pf):.2f} on {len(validation)} "
                           f"trades, {good}/{n_windows} regimes profitable")
    return passed, stats
