"""Walk-forward backtester over historical daily bars.

Measures each strategy channel's edge on a stretch of history WITHOUT touching
the live paper book or the run pipeline. It reuses the exact live machinery so
results reflect what actually trades:

  * entry gates            -> mcxbot.signals._CHANNEL_SCANS (per channel)
  * target / stop ladder   -> mcxbot.indicators.derive_target_stop
  * exit rules             -> a faithful re-implementation of mcxbot.exits
                              (stop-before-target, setup-broken, expiry)

For every bar the snapshot is recomputed on the window UP TO AND INCLUDING that
bar (never the future), so there is no look-ahead bias — identical to how a
live run only ever sees history up to "today".

What differs from live, and why:
  * News/sentiment are not historically available, so the technical channels
    run with NEUTRAL sentiment (which the live directional sentiment veto
    passes) and the sentiment-driven NEWS channel is excluded.
  * Toggle gates are off — seed variants carry no toggles, matching a fresh
    fleet before the LLM evolves any.
  * Position sizing/margin is not simulated per lot; instead each trade is
    scored in percentage terms and in R multiples (return / initial risk),
    which is the cleanest strategy-agnostic way to compare edges. A compounded
    equity curve is derived assuming a fixed fractional risk per trade.

Costs: a percent-of-turnover round-trip approximation (slippage both sides +
CTT + stamp + exchange + SEBI) is subtracted from every trade return, mirroring
the paper cost model in percentage terms.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict

import pandas as pd

import config
from mcxbot import signals, strategy_engine
from mcxbot.indicators import Snapshot, compute_snapshot, derive_target_stop

# The eight evolving technical channels; NEWS is sentiment-driven and excluded.
BACKTEST_CHANNELS = list(config.EVOLVING_CHANNELS)

# Empty macro/event context: seed variants carry no toggles, so nothing here is
# ever consulted, but the gate signatures require the shape.
_NEUTRAL_CONTEXT = {"macro": {}, "event_hints": {}}

# The pivot-ladder stop can occasionally sit a hair below entry (a pivot just
# under the close), giving a near-zero initial risk. Live economics cap that
# trade's exposure via margin sizing, but an R multiple = pnl / risk would
# explode. Daily-bar commodity futures gap far more than a fraction of a
# percent, so we floor the risk denominator at a realistic minimum stop when
# computing R (this does NOT change which trades are taken — only how the R
# metric scales them). Percentage returns (pnl_pct) are unaffected and remain
# the primary performance measure.
MIN_RISK_PCT_FOR_R = 0.5


def round_trip_cost_pct() -> float:
    """Round-trip cost as a percent of price (turnover), from the paper model.

    All config PAPER_*_PCT values are already expressed in percent, so this is
    directly subtractable from a trade's percentage return."""
    return (
        2 * config.PAPER_SLIPPAGE_PCT        # adverse fill each side
        + config.PAPER_CTT_PCT_SELL          # CTT, sell side only
        + config.PAPER_STAMP_PCT_BUY         # stamp duty, buy side only
        + 2 * config.PAPER_EXCH_TXN_PCT      # exchange txn, both sides
        + 2 * config.PAPER_SEBI_PCT          # SEBI fee, both sides
    )


@dataclass
class BTTrade:
    channel: str
    commodity: str
    direction: str
    entry_date: str
    entry_price: float
    exit_date: str
    exit_price: float
    status: str
    bars_held: int
    risk_pct: float          # initial entry->stop distance, %
    gross_pnl_pct: float     # exit vs entry, %, before costs
    pnl_pct: float           # net of round-trip costs
    r_multiple: float        # net pnl / initial risk


@dataclass
class _OpenPos:
    direction: str
    entry_price: float
    target: float
    stop: float
    risk_pct: float
    entry_i: int
    entry_date: str


# ---------------------------------------------------------------------------
# Snapshot precompute (once per commodity, reused across every channel)
# ---------------------------------------------------------------------------

def snapshots_over_time(commodity: str, df: pd.DataFrame,
                        start_bar: int) -> dict[int, Snapshot | None]:
    """Snapshot at each bar i>=start_bar, computed on df.iloc[:i+1] only."""
    snaps: dict[int, Snapshot | None] = {}
    for i in range(start_bar, len(df)):
        try:
            snaps[i] = compute_snapshot(commodity, df.iloc[: i + 1],
                                        config.MACD_CROSS_LOOKBACK)
        except Exception:
            snaps[i] = None
    return snaps


# ---------------------------------------------------------------------------
# Exit logic — faithful to mcxbot/exits.py, direction-aware, bar-indexed.
# Sentiment is neutral in backtest, so the sentiment-driven exit never fires.
# ---------------------------------------------------------------------------

def _evaluate_exit(pos: _OpenPos, snap: Snapshot, bars_held: int,
                   sma_bars: int) -> tuple[str | None, float | None]:
    is_long = pos.direction == "LONG"

    stop_hit = snap.low <= pos.stop if is_long else snap.high >= pos.stop
    target_hit = snap.high >= pos.target if is_long else snap.low <= pos.target

    if stop_hit:                       # stop before target on the same bar
        return "STOPPED_OUT", pos.stop
    if target_hit:
        return "TARGET_HIT", pos.target

    if is_long:
        if snap.closes_below_sma20 >= sma_bars:
            return "SETUP_BROKEN", snap.close
        if snap.macd_bearish_cross_today and snap.rsi < config.SETUP_BROKEN_RSI:
            return "SETUP_BROKEN", snap.close
    else:
        if snap.closes_above_sma20 >= sma_bars:
            return "SETUP_BROKEN", snap.close
        if snap.macd_bullish_cross_today and snap.rsi > 100 - config.SETUP_BROKEN_RSI:
            return "SETUP_BROKEN", snap.close

    if bars_held > config.MAX_HOLDING_DAYS:
        return "EXPIRED", snap.close
    return None, None


def _close_trade(pos: _OpenPos, channel: str, commodity: str, exit_i: int,
                 exit_date: str, exit_price: float, status: str,
                 cost_pct: float) -> BTTrade:
    sign = 1 if pos.direction == "LONG" else -1
    gross = sign * (exit_price - pos.entry_price) / pos.entry_price * 100
    net = gross - cost_pct
    r = net / max(pos.risk_pct, MIN_RISK_PCT_FOR_R)
    return BTTrade(
        channel=channel, commodity=commodity, direction=pos.direction,
        entry_date=pos.entry_date, entry_price=round(pos.entry_price, 2),
        exit_date=exit_date, exit_price=round(float(exit_price), 2),
        status=status, bars_held=exit_i - pos.entry_i,
        risk_pct=round(pos.risk_pct, 3), gross_pnl_pct=round(gross, 3),
        pnl_pct=round(net, 3), r_multiple=round(r, 3),
    )


# ---------------------------------------------------------------------------
# Per-commodity walk for one channel/variant
# ---------------------------------------------------------------------------

def simulate_channel_commodity(commodity: str, df: pd.DataFrame, channel: str,
                               params: dict, snaps: dict[int, Snapshot | None],
                               cost_pct: float) -> list[BTTrade]:
    """One channel, one commodity: enter on the first bar whose gate passes
    (LONG preferred, else SHORT), hold until an exit rule fires, then repeat.
    At most one open position at a time — matches the live one-active-pick rule
    per commodity, isolated per channel so channel edges compare cleanly."""
    _, gate_fn, rr_key, _, _ = signals._CHANNEL_SCANS[channel]
    dates = [d.strftime("%Y-%m-%d") for d in df.index]
    n = len(df)
    start = config.MIN_HISTORY_BARS

    trades: list[BTTrade] = []
    pos: _OpenPos | None = None
    sma_bars = (config.PULLBACK_SETUP_BROKEN_SMA_BARS
                if channel.startswith("PULLBACK") else config.SETUP_BROKEN_SMA_BARS)

    for i in range(start, n):
        snap = snaps.get(i)
        if snap is None:
            continue

        if pos is not None:
            status, exit_price = _evaluate_exit(pos, snap, i - pos.entry_i, sma_bars)
            if status:
                trades.append(_close_trade(pos, channel, commodity, i, dates[i],
                                           exit_price, status, cost_pct))
                pos = None

        # exit-then-maybe-enter on the same bar mirrors a live run (evaluate
        # exits, then scan fresh picks for a now-free commodity).
        if pos is None:
            for direction in ("LONG", "SHORT"):
                if not gate_fn(snap, params, _NEUTRAL_CONTEXT, direction):
                    continue
                target, stop = derive_target_stop(snap, config.MIN_MOVE_PCT,
                                                  config.MAX_RISK_PCT, direction)
                if target is None:
                    continue
                sign = 1 if direction == "LONG" else -1
                move = sign * (target - snap.close) / snap.close * 100
                risk = sign * (snap.close - stop) / snap.close * 100
                if move < config.MIN_MOVE_PCT or risk <= 0:
                    continue
                if move / risk < params[rr_key]:
                    continue
                pos = _OpenPos(direction=direction, entry_price=snap.close,
                               target=target, stop=stop, risk_pct=risk,
                               entry_i=i, entry_date=dates[i])
                break

    # An open position at the end of the window is left unrealized (not counted).
    return trades


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def summarize(trades: list[BTTrade], risk_frac: float) -> dict:
    """Aggregate stats for a set of trades (a channel, a commodity, or all).

    risk_frac is the fraction of equity risked per trade used only for the
    compounded equity return (e.g. 0.015 for PAPER_RISK_PCT_PER_TRADE)."""
    if not trades:
        return {
            "trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "avg_win": 0.0, "avg_loss": 0.0, "profit_factor": None,
            "expectancy_pct": 0.0, "total_return_pct": 0.0, "avg_r": 0.0,
            "total_r": 0.0, "max_drawdown_pct": 0.0, "avg_bars_held": 0.0,
            "long_trades": 0, "short_trades": 0, "compounded_return_pct": 0.0,
        }
    pnls = [t.pnl_pct for t in trades]
    rs = [t.r_multiple for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gross_profit = sum(wins)
    gross_loss = -sum(losses)

    # max drawdown on the cumulative (additive) R-curve, in R units -> % via risk
    cum = peak = maxdd_r = 0.0
    for r in sorted_by_time_r(trades):
        cum += r
        peak = max(peak, cum)
        maxdd_r = min(maxdd_r, cum - peak)

    # compounded equity assuming fixed fractional risk per trade
    eq = 1.0
    for t in _sorted_by_exit(trades):
        eq *= (1 + t.r_multiple * risk_frac)

    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(trades) * 100,
        "avg_win": _mean(wins),
        "avg_loss": _mean(losses),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "expectancy_pct": _mean(pnls),
        "total_return_pct": sum(pnls),
        "avg_r": _mean(rs),
        "total_r": sum(rs),
        "max_drawdown_pct": maxdd_r * (risk_frac * 100),  # R drawdown -> % of equity
        "avg_bars_held": _mean([t.bars_held for t in trades]),
        "long_trades": sum(1 for t in trades if t.direction == "LONG"),
        "short_trades": sum(1 for t in trades if t.direction == "SHORT"),
        "compounded_return_pct": (eq - 1) * 100,
    }


def _sorted_by_exit(trades: list[BTTrade]) -> list[BTTrade]:
    return sorted(trades, key=lambda t: (t.exit_date, t.entry_date))


def sorted_by_time_r(trades: list[BTTrade]) -> list[float]:
    return [t.r_multiple for t in _sorted_by_exit(trades)]


@dataclass
class BacktestResult:
    provider: str
    data_from: str
    data_to: str
    bars: int
    commodities: list[str]
    cost_pct: float
    trades: list[BTTrade]
    channel_stats: dict[str, dict]       # channel -> summarize()
    commodity_stats: dict[str, dict]     # commodity -> summarize()
    overall: dict                        # summarize(all trades)
    ranking: list[str]                   # channels best -> worst by total_r

    def to_dict(self) -> dict:
        return {
            "provider": self.provider, "data_from": self.data_from,
            "data_to": self.data_to, "bars": self.bars,
            "commodities": self.commodities, "cost_pct": self.cost_pct,
            "trades": [asdict(t) for t in self.trades],
            "channel_stats": self.channel_stats,
            "commodity_stats": self.commodity_stats,
            "overall": self.overall, "ranking": self.ranking,
        }


def run_backtest(histories: dict[str, pd.DataFrame], provider: str = "?",
                 channels: list[str] | None = None,
                 risk_frac: float | None = None) -> BacktestResult:
    """Run every channel over every commodity's history and aggregate."""
    channels = channels or BACKTEST_CHANNELS
    risk_frac = (risk_frac if risk_frac is not None
                 else config.PAPER_RISK_PCT_PER_TRADE / 100.0)
    cost_pct = round_trip_cost_pct()
    start = config.MIN_HISTORY_BARS

    # dates span across all commodities
    all_dates: list[str] = []
    bars = 0
    commodities = sorted(histories)
    snapshots_by_commodity: dict[str, dict] = {}
    for commodity in commodities:
        df = histories[commodity]
        bars = max(bars, len(df))
        all_dates += [df.index[0].strftime("%Y-%m-%d"),
                      df.index[-1].strftime("%Y-%m-%d")]
        snapshots_by_commodity[commodity] = snapshots_over_time(commodity, df, start)

    all_trades: list[BTTrade] = []
    for channel in channels:
        # backtest uses seed/default params (a fresh, un-evolved fleet)
        params = strategy_engine.resolve_params(channel, None)
        for commodity in commodities:
            all_trades += simulate_channel_commodity(
                commodity, histories[commodity], channel, params,
                snapshots_by_commodity[commodity], cost_pct)

    channel_stats = {
        ch: summarize([t for t in all_trades if t.channel == ch], risk_frac)
        for ch in channels
    }
    commodity_stats = {
        c: summarize([t for t in all_trades if t.commodity == c], risk_frac)
        for c in commodities
    }
    overall = summarize(all_trades, risk_frac)
    # Rank by total percentage return captured (bounded and robust); total_r is
    # reported alongside but not used for ordering.
    ranking = sorted(
        [ch for ch in channels if channel_stats[ch]["trades"] > 0],
        key=lambda ch: channel_stats[ch]["total_return_pct"], reverse=True,
    )

    return BacktestResult(
        provider=provider,
        data_from=min(all_dates) if all_dates else "?",
        data_to=max(all_dates) if all_dates else "?",
        bars=bars, commodities=commodities, cost_pct=cost_pct,
        trades=all_trades, channel_stats=channel_stats,
        commodity_stats=commodity_stats, overall=overall, ranking=ranking,
    )
