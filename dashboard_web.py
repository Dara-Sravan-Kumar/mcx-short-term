"""Read-only web dashboard — observe the paper book, strategy ledger, picks,
macro context, and tagged commodity events without touching the pipeline.

Run with:  .venv\\Scripts\\python.exe -m streamlit run dashboard_web.py

Opens its own read-only SQLite connection (mode=ro) so it can never write to
or lock the database that run_daily.py is using — purely a viewer. Figures
are "as of the last run" (every 30 minutes during MCX hours), not live ticks.
"""
from __future__ import annotations

import sqlite3

import pandas as pd
import streamlit as st

import config
from mcxbot import db, strategy_engine

st.set_page_config(page_title="MCXBot Dashboard", page_icon="🛢️", layout="wide")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rows_to_df(rows) -> pd.DataFrame:
    return pd.DataFrame([dict(r) for r in rows]) if rows else pd.DataFrame()


conn = get_connection()

st.title("🛢️ MCXBot Dashboard")

top_left, top_right = st.columns([4, 1])
last_run = db.get_last_run(conn)
with top_left:
    if last_run:
        st.caption(
            f"Last run: **{last_run['run_date']} {last_run['run_slot']}** finished "
            f"{last_run['finished_at']} · provider {last_run['provider']} · "
            f"{last_run['commodities_scanned']} commodities · "
            f"{last_run['new_picks']} new picks · {last_run['exits']} exits"
        )
    else:
        st.caption("No runs logged yet.")
with top_right:
    if st.button("🔄 Refresh"):
        st.rerun()

# ---------------------------------------------------------------------------
# Paper book summary
# ---------------------------------------------------------------------------
st.header("Paper Book")
equity_row = db.get_latest_equity_row(conn)
book = db.get_paper_book(conn)

if equity_row and book:
    total_return_pct = (equity_row["equity"] - book["starting_cash"]) / book["starting_cash"] * 100
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Equity", f"₹{equity_row['equity']:,.0f}", f"{total_return_pct:+.2f}%")
    c2.metric("Cash", f"₹{equity_row['cash']:,.0f}")
    c3.metric("Margin Blocked", f"₹{equity_row['margin_blocked']:,.0f}")
    c4.metric("Unrealized P&L", f"₹{equity_row['unrealized_pnl']:+,.0f}")
    c5.metric("Realized P&L (cum)", f"₹{equity_row['realized_pnl_cum']:+,.0f}")
    util = (equity_row["margin_blocked"] / equity_row["equity"] * 100
            if equity_row["equity"] else 0.0)
    st.caption(f"as of {equity_row['date']} {equity_row['run_slot']} · "
               f"margin utilization {util:.0f}% · "
               f"started with ₹{book['starting_cash']:,.0f}")
else:
    st.info("No paper book activity yet.")

equity_curve = rows_to_df(db.get_equity_curve(conn))
if not equity_curve.empty:
    equity_curve["run"] = equity_curve["date"] + " " + equity_curve["run_slot"]
    st.line_chart(equity_curve.set_index("run")[["equity", "cash"]])

# ---------------------------------------------------------------------------
# Macro context
# ---------------------------------------------------------------------------
st.header("Macro Context")
ctx = db.get_latest_market_context(conn)
if ctx:
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Dollar Index", f"{ctx['dxy_close']:.2f}" if ctx["dxy_close"] else "-",
              f"{ctx['dxy_return_pct']:+.2f}%" if ctx["dxy_return_pct"] is not None else None)
    m1.caption(f"Regime: {ctx['dxy_regime'] or '-'}")
    m2.metric("US 10Y", f"{ctx['us10y_yield']:.2f}%" if ctx["us10y_yield"] else "-",
              f"{ctx['us10y_change']:+.3f}" if ctx["us10y_change"] is not None else None)
    m3.metric("USDINR", f"{ctx['usdinr']:.2f}" if ctx["usdinr"] else "-",
              f"{ctx['usdinr_return_pct']:+.2f}%" if ctx["usdinr_return_pct"] is not None else None)
    m4.metric("VIX", f"{ctx['vix']:.1f}" if ctx["vix"] else "-")
    m4.caption(f"Regime: {ctx['vix_regime'] or '-'}")
    m5.metric("Avg Sentiment", f"{ctx['avg_commodity_sentiment']:+.2f}"
              if ctx["avg_commodity_sentiment"] is not None else "-")
    m5.caption(f"S&P {ctx['sp500_return_pct']:+.2f}%"
               if ctx["sp500_return_pct"] is not None else "S&P: -")

    flags = []
    if ctx["risk_off"]:
        flags.append("🔴 Risk-off (VIX high + S&P down)")
    if ctx["global_crash"]:
        flags.append("🔴 Global crash day")
    st.write(" · ".join(flags) if flags else "🟢 No risk flags")
    st.caption(f"as of {ctx['date']} {ctx['run_slot']}")
else:
    st.info("No macro context recorded yet.")

# ---------------------------------------------------------------------------
# Commodity events (LLM-tagged macro drivers)
# ---------------------------------------------------------------------------
st.header("Tagged Commodity Events")
events = rows_to_df(db.get_recent_events(conn, limit=30))
if not events.empty:
    st.dataframe(
        events[["date", "run_slot", "commodity", "event_type", "direction_hint",
                "confidence", "note"]],
        width="stretch", hide_index=True,
    )
else:
    st.caption("No events tagged yet (populated on anchor runs with LLM sentiment).")

# ---------------------------------------------------------------------------
# Strategy ledger
# ---------------------------------------------------------------------------
st.header("Strategy Ledger")
ledger_stats = db.get_strategy_ledger_stats(conn)
all_active = [s for ch in (*config.EVOLVING_CHANNELS, "NEWS")
              for s in db.get_active_strategies(conn, channel=ch)]
weights = strategy_engine.current_capital_weights(conn)

ledger_rows = []
for s in all_active:
    key = s["variant_key"]
    stats = ledger_stats.get(key, {"closed": 0, "win_rate": 0.0, "realized_pnl": 0.0,
                                   "profit_factor": None})
    ledger_rows.append({
        "Variant": key,
        "Channel": s["channel"],
        "Closed": stats["closed"],
        "Win Rate %": round(stats["win_rate"], 1),
        "Realized P&L": round(stats["realized_pnl"], 0),
        "Profit Factor": (round(stats["profit_factor"], 2) if stats["profit_factor"] is not None
                          else float("nan")),
        "Capital Weight %": round(weights.get(key, 0.0), 1),
        "Origin": s["origin"],
        "Graduate": "🏆" if s["graduate_candidate"] else "",
    })
ledger_df = pd.DataFrame(ledger_rows).sort_values(["Channel", "Variant"]) if ledger_rows else pd.DataFrame()
st.dataframe(ledger_df, width="stretch", hide_index=True)

retired = rows_to_df([s for s in db.get_all_strategies(conn) if s["status"] == "RETIRED"])
if not retired.empty:
    with st.expander(f"Retired variants ({len(retired)})"):
        st.dataframe(
            retired[["channel", "variant_key", "retired_at", "retired_reason",
                     "parent_variant_key"]],
            width="stretch", hide_index=True,
        )

# ---------------------------------------------------------------------------
# Open paper positions & active picks
# ---------------------------------------------------------------------------
left, right = st.columns(2)

with left:
    st.subheader("Open Paper Positions")
    open_pos = rows_to_df(db.get_open_paper_positions(conn))
    if not open_pos.empty:
        st.dataframe(
            open_pos[["commodity", "direction", "strategy", "lots", "trade_symbol",
                      "entry_fill_price", "margin_blocked", "target_price",
                      "stop_price", "entry_date"]],
            width="stretch", hide_index=True,
        )
    else:
        st.caption("No open paper positions.")

with right:
    st.subheader("Active Picks")
    active_picks = rows_to_df(db.get_active_picks(conn))
    if not active_picks.empty:
        st.dataframe(
            active_picks[["commodity", "direction", "channel", "entry_price",
                          "target_price", "stop_price", "entry_date"]],
            width="stretch", hide_index=True,
        )
    else:
        st.caption("No active picks.")

# ---------------------------------------------------------------------------
# Recent activity
# ---------------------------------------------------------------------------
st.header("Recent Activity")
r1, r2 = st.columns(2)

with r1:
    st.subheader("Recently Closed Picks")
    closed_picks = rows_to_df(db.get_recent_closed_picks(conn, limit=15))
    if not closed_picks.empty:
        st.dataframe(
            closed_picks[["commodity", "direction", "channel", "status",
                          "entry_price", "exit_price", "exit_date", "exit_reason"]],
            width="stretch", hide_index=True,
        )
    else:
        st.caption("No closed picks yet.")

with r2:
    st.subheader("Recently Closed Paper Trades")
    closed_paper = rows_to_df(db.get_recent_closed_paper_positions(conn, limit=15))
    if not closed_paper.empty:
        st.dataframe(
            closed_paper[["commodity", "direction", "strategy", "lots",
                          "realized_pnl", "exit_date", "exit_reason"]],
            width="stretch", hide_index=True,
        )
    else:
        st.caption("No closed paper trades yet.")

conn.close()
