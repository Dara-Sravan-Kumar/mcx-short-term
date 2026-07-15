"""Re-evaluation of ACTIVE picks every run — the exit engine, direction-aware.

Order of checks per pick (conservative: stop before target on the same bar):
  1. STOPPED_OUT   LONG: low <= stop      SHORT: high >= stop
  2. TARGET_HIT    LONG: high >= target   SHORT: low <= target
  3. SETUP_BROKEN  trend/momentum/sentiment breakdown (mirrored for shorts)
  4. EXPIRED       held > MAX_HOLDING_DAYS trading days
"""
from __future__ import annotations

import sqlite3

import config
from mcxbot import db
from mcxbot.indicators import Snapshot


def _trading_days_held(entry_date: str, history_index) -> int:
    """Count trading bars since entry using the commodity's own bar index."""
    dates = [d.strftime("%Y-%m-%d") for d in history_index]
    try:
        start = dates.index(entry_date)
        return len(dates) - 1 - start
    except ValueError:
        return sum(1 for d in dates if d > entry_date)


def _check_setup_broken_long(pick, snap: Snapshot, sent: float,
                             sma_bars: int) -> tuple[str, float] | None:
    if snap.closes_below_sma20 >= sma_bars:
        return (f"Setup broken: closed below SMA20 for "
                f"{snap.closes_below_sma20} consecutive days", snap.close)
    if snap.macd_bearish_cross_today and snap.rsi < config.SETUP_BROKEN_RSI:
        return (f"Setup broken: MACD bearish crossover with RSI {snap.rsi:.0f}",
                snap.close)
    if sent <= config.SENTIMENT_EXIT_MAX:
        return (f"News sentiment breakdown ({sent:+.2f})", snap.close)
    return None


def _check_setup_broken_short(pick, snap: Snapshot, sent: float,
                              sma_bars: int) -> tuple[str, float] | None:
    if snap.closes_above_sma20 >= sma_bars:
        return (f"Setup broken: closed above SMA20 for "
                f"{snap.closes_above_sma20} consecutive days", snap.close)
    if snap.macd_bullish_cross_today and snap.rsi > 100 - config.SETUP_BROKEN_RSI:
        return (f"Setup broken: MACD bullish crossover with RSI {snap.rsi:.0f}",
                snap.close)
    if sent >= -config.SENTIMENT_EXIT_MAX:
        return (f"News sentiment turned against short ({sent:+.2f})", snap.close)
    return None


def evaluate_active_picks(conn: sqlite3.Connection, snapshots: dict[str, Snapshot],
                          histories: dict, sentiments: dict[str, dict],
                          date: str, warnings: list[str]) -> list[dict]:
    """Apply exit logic to every ACTIVE pick. Returns list of closed picks."""
    closed = []
    for pick in db.get_active_picks(conn):
        commodity = pick["commodity"]
        direction = pick["direction"]
        snap = snapshots.get(commodity)
        if snap is None:
            warnings.append(f"{commodity}: no fresh data — active pick left untouched")
            continue
        if pick["entry_date"] == date:
            continue  # suggested today; evaluate from tomorrow

        is_long = direction == "LONG"

        # Track running excursion every run (direction-aware) so a closed trade
        # carries how far it went for/against before exit. Adverse = worst price
        # against the position (LONG: lowest low; SHORT: highest high); favorable
        # is the opposite extreme. Seeded from entry so a trade that only ever
        # moved one way still records a sane pair.
        mae = pick["mae_price"] if pick["mae_price"] is not None else pick["entry_price"]
        mfe = pick["mfe_price"] if pick["mfe_price"] is not None else pick["entry_price"]
        if is_long:
            mae, mfe = min(mae, snap.low), max(mfe, snap.high)
        else:
            mae, mfe = max(mae, snap.high), min(mfe, snap.low)
        db.update_pick_excursion(conn, pick["id"], mae, mfe)

        status = exit_price = reason = None

        stop_hit = snap.low <= pick["stop_price"] if is_long \
            else snap.high >= pick["stop_price"]
        target_hit = snap.high >= pick["target_price"] if is_long \
            else snap.low <= pick["target_price"]

        if stop_hit:
            status = "STOPPED_OUT"
            exit_price = pick["stop_price"]
            reason = "Hit stop loss" + (" (support broken)" if is_long
                                        else " (resistance reclaimed)")
        elif target_hit:
            status = "TARGET_HIT"
            exit_price = pick["target_price"]
            reason = "Target reached - book profit"
        else:
            sent = (sentiments.get(commodity) or {}).get("score", 0.0) or 0.0
            # pullback entries sit AT SMA20 and get more room before the
            # consecutive-closes rule fires; variant keys are channel-prefixed
            sma_bars = (config.PULLBACK_SETUP_BROKEN_SMA_BARS
                        if pick["channel"].startswith("PULLBACK")
                        else config.SETUP_BROKEN_SMA_BARS)
            check = _check_setup_broken_long if is_long else _check_setup_broken_short
            broken = check(pick, snap, sent, sma_bars)
            if broken is not None:
                status = "SETUP_BROKEN"
                reason, exit_price = broken
            else:
                hist = histories.get(commodity)
                days = (_trading_days_held(pick["entry_date"], hist.index)
                        if hist is not None else 0)
                if days > config.MAX_HOLDING_DAYS:
                    status = "EXPIRED"
                    exit_price = snap.close
                    reason = (f"Max holding period ({config.MAX_HOLDING_DAYS} "
                              "trading days) - no longer required")

        if status:
            db.close_pick(conn, pick["id"], status, date,
                          round(float(exit_price), 2), reason)
            sign = 1 if is_long else -1
            pnl = sign * (exit_price - pick["entry_price"]) / pick["entry_price"] * 100
            closed.append({
                "commodity": commodity, "direction": direction, "status": status,
                "entry_date": pick["entry_date"], "entry_price": pick["entry_price"],
                "exit_price": round(float(exit_price), 2),
                "exit_reason": reason, "pnl_pct": round(pnl, 2),
                "channel": pick["channel"],
            })
    return closed
