"""Contract math for MCX futures — the one place that knows lots, ticks,
margins, directional P&L, and proxy-price -> MCX-quote conversion.

Conversion modes (config.COMMODITIES[...]["conv_mode"]):
- FUTURES:        mcx_price = proxy_price * USDINR * unit_factor * premium_factor
- ETC_CALIBRATED: the proxy is an LSE ETC that tracks % moves, not price levels.
                  The USD series is converted with USDINR then rescaled so the
                  LATEST bar equals ref_price_inr — every earlier bar keeps its
                  % relationship, so indicators/R:R are internally consistent
                  while absolute levels approximate the real MCX quote.
"""
from __future__ import annotations

import math

import pandas as pd

PRICE_COLS = ("Open", "High", "Low", "Close")


def convert_proxy_history(df: pd.DataFrame, spec: dict,
                          usdinr: pd.Series) -> pd.DataFrame:
    """Convert a proxy OHLCV frame (USD quotes) to MCX-equivalent INR quotes.

    usdinr is date-aligned onto df's index (ffill, then bfill for leading
    gaps — FX and commodity calendars differ). Volume passes through
    unconverted: it is only ever used for relative measures (ratios, CMF).
    """
    out = df.copy()
    fx = usdinr.reindex(out.index).ffill().bfill()

    factor = fx * spec["unit_factor"] * spec.get("premium_factor", 1.0)
    for col in PRICE_COLS:
        out[col] = out[col] * factor

    if spec["conv_mode"] == "ETC_CALIBRATED":
        last_close = float(out["Close"].iloc[-1])
        if last_close > 0:
            scale = spec["ref_price_inr"] / last_close
            for col in PRICE_COLS:
                out[col] = out[col] * scale
    return out


def contract_value(price: float, spec: dict) -> float:
    """Notional INR value of ONE lot at the given quoted price."""
    return price * spec["multiplier"]


def margin_per_lot(price: float, spec: dict) -> float:
    """Approximate SPAN+exposure margin blocked per lot (INR)."""
    return contract_value(price, spec) * spec["margin_pct"] / 100.0


def round_to_tick(price: float, spec: dict) -> float:
    """Round a price to the contract's minimum tick."""
    tick = spec["tick"]
    return round(round(price / tick) * tick, 4)


def direction_sign(direction: str) -> int:
    return 1 if direction == "LONG" else -1


def pnl(entry: float, exit_price: float, lots: int, spec: dict,
        direction: str) -> float:
    """Realized INR P&L for a round trip (before charges)."""
    return direction_sign(direction) * (exit_price - entry) * spec["multiplier"] * lots


def max_affordable_lots(cash: float, price: float, spec: dict,
                        per_lot_charges: float = 0.0) -> int:
    """How many lots the available cash can margin (floor, >= 0)."""
    need = margin_per_lot(price, spec) + per_lot_charges
    if need <= 0:
        return 0
    return max(0, math.floor(cash / need))
