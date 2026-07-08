"""Real order placement — HARD-DISABLED in v1.

The path to live trading is deliberate and gated twice:
1. config.PLACE_ORDER_ENABLED is False and stays False until you flip it
   after reviewing paper results.
2. Even when enabled, only strategy variants with graduate_candidate=1
   (paper-proven: >=55% win rate over 50+ closed trades, positive P&L —
   see mcxbot/strategy_engine.py) may route an order.

The Dhan order API (POST /v2/orders with securityId/exchangeSegment MCX_COMM)
would slot in below when that day comes; until then this module exists so the
gate logic is tested and visible, not hidden in a TODO.
"""
from __future__ import annotations

import sqlite3

import config
from mcxbot import db


def place_order(conn: sqlite3.Connection, strategy_variant_key: str,
                order: dict, warnings: list[str]) -> dict:
    """Always blocked in v1. Returns {"status": "BLOCKED", "reason": ...}."""
    if not config.PLACE_ORDER_ENABLED:
        return {"status": "BLOCKED",
                "reason": "PLACE_ORDER_ENABLED is False (v1 is paper-only)"}

    graduated = {s["variant_key"] for s in db.get_active_strategies(conn)
                 if s["graduate_candidate"]}
    if strategy_variant_key not in graduated:
        return {"status": "BLOCKED",
                "reason": f"{strategy_variant_key} is not a graduate candidate - "
                          "only paper-proven strategies may trade live"}

    creds = config.dhan_settings()
    if not creds["client_id"] or not creds["access_token"]:
        return {"status": "BLOCKED", "reason": "Dhan credentials not configured"}

    # Live order routing intentionally not implemented in v1.
    warnings.append("place_order: live routing not implemented - order not sent")
    return {"status": "BLOCKED", "reason": "live order routing not implemented in v1"}
