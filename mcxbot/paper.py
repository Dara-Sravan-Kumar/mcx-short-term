"""Paper trading engine — futures book over the pick/exit signals.

One shared virtual book (config.PAPER_STARTING_CASH) trades every new pick
from any channel in LOTS with blocked margin; positions are tagged by
strategy variant for P&L attribution. Long AND short.

Cash mechanics (documented simplification: static SPAN-approx margin, no
daily mark-to-market settlement):
  entry:  cash -= margin_blocked + entry_charges
  exit:   cash += margin_blocked + realized_pnl - exit_charges
  equity = cash + total margin blocked + total unrealized P&L

Order sides: LONG opens with BUY / closes with SELL; SHORT opens with SELL /
closes with BUY. CTT applies to SELL orders only, stamp duty to BUY orders
only (MCX non-agri rates in config). Fills are the signal/exit price nudged
adversely by PAPER_SLIPPAGE_PCT and rounded to the contract tick; a gap
through the stop fills at the stop in paper but could be worse in reality.
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass

import config
from mcxbot import contracts, db
from mcxbot.indicators import Snapshot


def _pct(x: float) -> float:
    return x / 100.0


@dataclass
class CostBreakdown:
    brokerage: float
    ctt: float
    exch_txn: float
    sebi: float
    stamp: float
    gst: float

    @property
    def total(self) -> float:
        return self.brokerage + self.ctt + self.exch_txn + self.sebi + self.stamp + self.gst


def entry_fill(ref_price: float, spec: dict, direction: str) -> float:
    """Adverse fill for the OPENING order: long buys higher, short sells lower."""
    slip = _pct(config.PAPER_SLIPPAGE_PCT)
    fill = ref_price * (1 + slip) if direction == "LONG" else ref_price * (1 - slip)
    return contracts.round_to_tick(fill, spec)


def exit_fill(ref_price: float, spec: dict, direction: str) -> float:
    """Adverse fill for the CLOSING order: long sells lower, short buys higher."""
    slip = _pct(config.PAPER_SLIPPAGE_PCT)
    fill = ref_price * (1 - slip) if direction == "LONG" else ref_price * (1 + slip)
    return contracts.round_to_tick(fill, spec)


def order_costs(lots: int, fill_price: float, spec: dict, side: str) -> CostBreakdown:
    """MCX non-agri cost model for one order. side is BUY or SELL."""
    turnover = fill_price * spec["multiplier"] * lots
    brokerage = config.PAPER_BROKERAGE_PER_ORDER
    ctt = turnover * _pct(config.PAPER_CTT_PCT_SELL) if side == "SELL" else 0.0
    exch = turnover * _pct(config.PAPER_EXCH_TXN_PCT)
    sebi = turnover * _pct(config.PAPER_SEBI_PCT)
    stamp = turnover * _pct(config.PAPER_STAMP_PCT_BUY) if side == "BUY" else 0.0
    gst = _pct(config.PAPER_GST_PCT) * (brokerage + exch + sebi)
    return CostBreakdown(brokerage, ctt, exch, sebi, stamp, gst)


def _entry_side(direction: str) -> str:
    return "BUY" if direction == "LONG" else "SELL"


def _exit_side(direction: str) -> str:
    return "SELL" if direction == "LONG" else "BUY"


def size_position(equity: float, cash: float, total_margin_used: float,
                  entry_ref: float, stop: float, spec: dict, direction: str,
                  budget_cap: float | None = None,
                  commodity: str | None = None) -> tuple[int, str]:
    """Lot sizing: risk PAPER_RISK_PCT_PER_TRADE of equity between entry and
    stop, capped by per-position margin %, total margin utilization, available
    cash, and (optionally) the strategy's remaining margin budget for today.

    Small-trade rule: a non-exempt commodity whose single lot would block more
    than PAPER_MAX_MARGIN_PER_POSITION is skipped entirely (no big trades);
    PAPER_MARGIN_CEILING_EXEMPT commodities bypass this ceiling.

    Returns (lots, note); lots 0 means skip and the note says why.
    """
    sign = 1 if direction == "LONG" else -1
    risk_per_unit = sign * (entry_ref - stop)
    if risk_per_unit <= 0:
        return 0, "invalid stop (on the wrong side of entry)"
    risk_per_lot = risk_per_unit * spec["multiplier"]

    fill = entry_fill(entry_ref, spec, direction)
    margin_lot = contracts.margin_per_lot(fill, spec)
    if margin_lot <= 0:
        return 0, "invalid margin"

    ceiling = config.PAPER_MAX_MARGIN_PER_POSITION
    exempt = commodity in config.PAPER_MARGIN_CEILING_EXEMPT
    if ceiling is not None and not exempt and margin_lot > ceiling:
        return 0, (f"1 lot blocks Rs {margin_lot:,.0f} margin, over the "
                   f"Rs {ceiling:,.0f} small-trade ceiling (no big trades)")

    # variable charges per lot on the opening order (brokerage handled as fixed)
    per_lot_charges = order_costs(1, fill, spec, _entry_side(direction)).total \
        - config.PAPER_BROKERAGE_PER_ORDER * (1 + _pct(config.PAPER_GST_PCT))
    fixed_charges = config.PAPER_BROKERAGE_PER_ORDER * (1 + _pct(config.PAPER_GST_PCT))

    lots_risk = math.floor(equity * _pct(config.PAPER_RISK_PCT_PER_TRADE) / risk_per_lot)
    lots_pos = math.floor(equity * _pct(config.PAPER_MAX_MARGIN_PCT_PER_POSITION)
                          / margin_lot)
    util_room = equity * _pct(config.PAPER_MARGIN_UTILIZATION_CAP_PCT) - total_margin_used
    lots_util = math.floor(util_room / margin_lot) if util_room > 0 else 0
    available = cash - config.PAPER_MIN_CASH_BUFFER - fixed_charges
    lots_cash = (math.floor(available / (margin_lot + per_lot_charges))
                 if available > 0 else 0)

    caps = {"risk": lots_risk, "position margin cap": lots_pos,
            "margin utilization": lots_util, "cash": lots_cash}
    if budget_cap is not None:
        caps["strategy budget"] = math.floor(budget_cap / margin_lot) if budget_cap > 0 else 0
    # Soft ceiling: keep positions small so the whole fleet can trade off one
    # book. Floored at 1 lot — whole-lot contracts (GOLD/COPPER/...) cost more
    # than the target per lot, and we still want them tested, not excluded.
    if config.PAPER_TARGET_MARGIN_PER_POSITION is not None:
        caps["target size"] = max(1, math.floor(
            config.PAPER_TARGET_MARGIN_PER_POSITION / margin_lot))
    # Hard small-trade ceiling for non-exempt commodities (exempt metals bypass).
    if ceiling is not None and not exempt:
        caps["small-trade ceiling"] = math.floor(ceiling / margin_lot)

    lots = min(caps.values())
    if lots < 1:
        if caps.get("strategy budget") == 0:
            return 0, "strategy budget exhausted for today"
        if lots_risk < 1:
            return 0, (f"one lot risks Rs {risk_per_lot:,.0f} - more than "
                       f"{config.PAPER_RISK_PCT_PER_TRADE}% of equity "
                       "(contract too large for this book)")
        if lots_pos < 1 or lots_util < 1:
            return 0, (f"margin Rs {margin_lot:,.0f}/lot exceeds the "
                       "margin caps (contract too large for this book)")
        return 0, f"insufficient free cash (Rs {cash:,.0f})"
    binding = min(caps, key=caps.get)
    detail = ", ".join(f"{name} {q}" for name, q in caps.items())
    return lots, f"sized by {binding} ({detail})"


def _unrealized(pos, snapshots: dict[str, Snapshot]) -> float:
    snap = snapshots.get(pos["commodity"])
    ltp = snap.close if snap else pos["entry_fill_price"]
    sign = 1 if pos["direction"] == "LONG" else -1
    return sign * (ltp - pos["entry_fill_price"]) * pos["multiplier"] * pos["lots"]


def open_positions_for_picks(conn: sqlite3.Connection, new_picks: list[dict],
                             snapshots: dict[str, Snapshot], run_date: str,
                             run_slot: str, warnings: list[str],
                             capital_weights: dict[str, float] | None = None) -> list[dict]:
    """Paper-open every new pick (any channel, either direction) from the
    shared book. capital_weights caps each strategy's total blocked margin at
    weight% of equity. Returns one action dict per pick: opens and visible SKIPs."""
    capital_weights = capital_weights or {}
    actions = []
    for pick in new_picks:
        book = db.get_paper_book(conn)
        open_pos = db.get_open_paper_positions(conn)
        total_margin = sum(p["margin_blocked"] for p in open_pos)
        equity = book["cash"] + total_margin + sum(
            _unrealized(p, snapshots) for p in open_pos)

        commodity = pick["commodity"]
        direction = pick["direction"]
        spec = config.COMMODITIES[commodity]
        strategy = pick.get("channel", "TECHNICAL")
        entry_ref = pick["entry_price"]

        budget_cap = None
        weight_pct = capital_weights.get(strategy)
        if weight_pct is not None:
            deployed = db.get_deployed_margin_by_strategy(conn).get(strategy, 0.0)
            budget_cap = equity * weight_pct / 100.0 - deployed

        lots, note = size_position(equity, book["cash"], total_margin, entry_ref,
                                   pick["stop_price"], spec, direction,
                                   budget_cap=budget_cap, commodity=commodity)
        if lots < 1:
            actions.append({
                "action": "SKIP", "commodity": commodity, "direction": direction,
                "strategy": strategy, "note": f"not papered: {note}",
            })
            continue

        fill = entry_fill(entry_ref, spec, direction)
        side = _entry_side(direction)
        costs = order_costs(lots, fill, spec, side)
        margin_blocked = contracts.margin_per_lot(fill, spec) * lots
        turnover = fill * spec["multiplier"] * lots
        cash_delta = -(margin_blocked + costs.total)
        cash_after = book["cash"] + cash_delta
        sign = 1 if direction == "LONG" else -1
        risk_amt = sign * (entry_ref - pick["stop_price"]) * spec["multiplier"] * lots
        reason = (f"{note}; risking Rs {risk_amt:,.0f} "
                  f"({risk_amt / equity * 100:.1f}% of equity)")

        position_id = db.open_paper_position(
            conn,
            pos={
                "strategy": strategy, "commodity": commodity,
                "trade_symbol": spec["trade_symbol"], "direction": direction,
                "pick_id": pick.get("id"), "lots": lots,
                "multiplier": spec["multiplier"], "lot_desc": spec["lot_desc"],
                "entry_date": run_date, "entry_ref_price": entry_ref,
                "entry_fill_price": fill, "entry_charges": round(costs.total, 2),
                "margin_blocked": round(margin_blocked, 2),
                "target_price": pick["target_price"], "stop_price": pick["stop_price"],
                "sentiment_at_entry": pick.get("sentiment_at_entry"),
                "rationale": pick.get("rationale"),
            },
            trade={
                "strategy": strategy, "commodity": commodity,
                "trade_symbol": spec["trade_symbol"], "direction": direction,
                "side": side, "trade_date": run_date, "run_slot": run_slot,
                "lots": lots, "multiplier": spec["multiplier"],
                "ref_price": entry_ref, "fill_price": fill,
                "turnover": round(turnover, 2),
                "brokerage": round(costs.brokerage, 2), "ctt": round(costs.ctt, 2),
                "exch_txn": round(costs.exch_txn, 4), "sebi": round(costs.sebi, 4),
                "stamp": round(costs.stamp, 2), "gst": round(costs.gst, 2),
                "total_charges": round(costs.total, 2),
                "cash_delta": round(cash_delta, 2), "cash_after": round(cash_after, 2),
                "sentiment_at_entry": pick.get("sentiment_at_entry"),
                "reason": reason,
            },
        )
        if position_id is None:
            warnings.append(f"{commodity}: open paper position already exists — skipped")
            continue
        actions.append({
            "action": "OPEN", "commodity": commodity, "direction": direction,
            "strategy": strategy, "trade_symbol": spec["trade_symbol"],
            "lots": lots, "lot_desc": spec["lot_desc"], "fill_price": fill,
            "margin_blocked": round(margin_blocked, 2),
            "charges": round(costs.total, 2),
            "target_price": pick["target_price"], "stop_price": pick["stop_price"],
            "reward_risk": pick.get("reward_risk"),
            "cash_after": round(cash_after, 2), "rationale": pick.get("rationale"),
            "note": reason,
        })
    return actions


def close_positions_for_exits(conn: sqlite3.Connection, closed_picks: list[dict],
                              run_date: str, run_slot: str,
                              warnings: list[str]) -> list[dict]:
    """Paper-close open positions whose underlying pick just closed."""
    actions = []
    for exit_ in closed_picks:
        # match the position opened by the SAME variant (multiple variants can
        # hold the same commodity); fall back to by-commodity for legacy exits.
        pos = db.get_open_paper_position(conn, exit_["commodity"], exit_.get("channel"))
        if pos is None:
            continue  # pick predates the paper book or was never papered
        spec = config.COMMODITIES[pos["commodity"]]
        direction = pos["direction"]

        exit_ref = exit_["exit_price"]
        fill = exit_fill(exit_ref, spec, direction)
        side = _exit_side(direction)
        costs = order_costs(pos["lots"], fill, spec, side)
        turnover = fill * spec["multiplier"] * pos["lots"]
        gross_pnl = contracts.pnl(pos["entry_fill_price"], fill, pos["lots"],
                                  spec, direction)
        realized = gross_pnl - pos["entry_charges"] - costs.total
        cash_delta = pos["margin_blocked"] + gross_pnl - costs.total
        book = db.get_paper_book(conn)
        cash_after = book["cash"] + cash_delta

        db.close_paper_position(
            conn, pos["id"],
            exit_fields={
                "exit_date": run_date, "exit_fill_price": fill,
                "exit_charges": round(costs.total, 2),
                "realized_pnl": round(realized, 2),
                "exit_reason": f"{exit_['status']}: {exit_['exit_reason']}",
            },
            trade={
                "strategy": pos["strategy"], "commodity": pos["commodity"],
                "trade_symbol": pos["trade_symbol"], "direction": direction,
                "side": side, "trade_date": run_date, "run_slot": run_slot,
                "lots": pos["lots"], "multiplier": pos["multiplier"],
                "ref_price": exit_ref, "fill_price": fill,
                "turnover": round(turnover, 2),
                "brokerage": round(costs.brokerage, 2), "ctt": round(costs.ctt, 2),
                "exch_txn": round(costs.exch_txn, 4), "sebi": round(costs.sebi, 4),
                "stamp": round(costs.stamp, 2), "gst": round(costs.gst, 2),
                "total_charges": round(costs.total, 2),
                "cash_delta": round(cash_delta, 2), "cash_after": round(cash_after, 2),
                "sentiment_at_entry": pos["sentiment_at_entry"],
                "reason": f"{exit_['status']}: {exit_['exit_reason']}",
            },
        )
        actions.append({
            "action": "CLOSE", "commodity": pos["commodity"], "direction": direction,
            "strategy": pos["strategy"], "trade_symbol": pos["trade_symbol"],
            "lots": pos["lots"], "fill_price": fill,
            "realized_pnl": round(realized, 2),
            "realized_pct": round(realized / pos["margin_blocked"] * 100, 2),
            "charges": round(costs.total, 2), "status": exit_["status"],
            "exit_reason": exit_["exit_reason"],
            "entry_fill_price": pos["entry_fill_price"], "entry_date": pos["entry_date"],
            "cash_after": round(cash_after, 2),
        })
    return actions


def mark_to_market(conn: sqlite3.Connection, snapshots: dict[str, Snapshot],
                   run_date: str, run_slot: str, *, write: bool = True) -> dict:
    """Value the book at today's closes and log the equity curve point.

    write=False is used on non-MCX (proxy) runs: pass snapshots={} so every
    position marks at its own entry (zero unrealized) and the equity curve is
    NOT written. Proxy prices are a different scale than MCX contracts, so they
    must never mark the real paper book (see run_daily's mcx_live gate)."""
    book = db.get_paper_book(conn)
    positions = []
    total_margin = 0.0
    unrealized = 0.0
    for p in db.get_open_paper_positions(conn):
        snap = snapshots.get(p["commodity"])
        ltp = snap.close if snap else p["entry_fill_price"]
        upnl = _unrealized(p, snapshots)
        total_margin += p["margin_blocked"]
        unrealized += upnl
        if write:
            db.update_position_mark(conn, p["id"], ltp, upnl, f"{run_date} {run_slot}")
        positions.append({
            "commodity": p["commodity"], "direction": p["direction"],
            "strategy": p["strategy"], "trade_symbol": p["trade_symbol"],
            "lots": p["lots"], "lot_desc": p["lot_desc"],
            "entry_fill_price": p["entry_fill_price"], "entry_date": p["entry_date"],
            "ltp": round(ltp, 2), "margin_blocked": p["margin_blocked"],
            "entry_charges": p["entry_charges"],
            "unrealized_pnl": round(upnl, 2),
            "target_price": p["target_price"], "stop_price": p["stop_price"],
            "rationale": p["rationale"],
        })
    realized_cum = db.get_realized_pnl_cum(conn)
    equity = book["cash"] + total_margin + unrealized
    if write:
        db.upsert_paper_equity(conn, run_date, run_slot, round(book["cash"], 2),
                               round(total_margin, 2), round(unrealized, 2),
                               round(equity, 2), round(realized_cum, 2),
                               len(positions))
    return {
        "starting_cash": book["starting_cash"], "cash": round(book["cash"], 2),
        "margin_blocked": round(total_margin, 2), "equity": round(equity, 2),
        "unrealized_pnl": round(unrealized, 2),
        "realized_pnl_cum": round(realized_cum, 2),
        "total_return_pct": round((equity - book["starting_cash"])
                                  / book["starting_cash"] * 100, 2),
        "margin_utilization_pct": round(total_margin / equity * 100, 1) if equity > 0 else 0.0,
        "open_positions": positions,
        "strategy_stats": db.get_paper_stats(conn),
    }
