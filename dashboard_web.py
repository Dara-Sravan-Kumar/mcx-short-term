"""Read-only web dashboard for MCXBot — three top-level views over the same
SQLite state, each with its own tab bar:

  🟢 Live (real) — REAL-money trading. Off in v1 (PLACE_ORDER_ENABLED=False):
                   real orders route through mcxbot/broker.py only for strategy
                   variants that graduate off the paper book. This view tracks
                   graduation readiness and the broker/gate status — it lights
                   up once the model is proven and real trading is switched on.
  📝 Paper       — the paper book that is running NOW: current positions,
                   active picks, macro context/events, and the strategy fleet.
  📊 Analysis    — look back and validate: aggregate performance summary, full
                   history (equity curve, run log, closed trades), and the
                   walk-forward Backtest (run_backtest.py).

Run with:  .venv\\Scripts\\python.exe -m streamlit run dashboard_web.py

Opens its own read-only SQLite connection (mode=ro) so it can never write to
or lock the database that run_daily.py is using — purely a viewer. Paper/History
figures are "as of the last run" (every 30 minutes during MCX hours), not live
ticks. Backtest figures are as of the last `python run_backtest.py`.
"""
from __future__ import annotations

import json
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


def _pf(v) -> float:
    return round(v, 2) if isinstance(v, (int, float)) else float("nan")


conn = get_connection()

# ---------------------------------------------------------------------------
# Sidebar: mode selector + run banner
# ---------------------------------------------------------------------------
st.sidebar.title("🛢️ MCXBot")
view = st.sidebar.radio(
    "View",
    ["🟢 Live (real)", "📝 Paper", "📊 Analysis"],
    label_visibility="collapsed",
)
if st.sidebar.button("🔄 Refresh data"):
    st.rerun()

last_run = db.get_last_run(conn)
if last_run:
    st.sidebar.caption(
        f"**Last run** {last_run['run_date']} {last_run['run_slot']}\n\n"
        f"provider {last_run['provider']} · {last_run['commodities_scanned']} commodities · "
        f"{last_run['new_picks']} picks · {last_run['exits']} exits"
    )
else:
    st.sidebar.caption("No runs logged yet.")
st.sidebar.caption("Paper trading only — real orders "
                   f"{'ON ⚠️' if config.PLACE_ORDER_ENABLED else 'OFF'}.")


# ===========================================================================
# 📡 LIVE — current market read as of the last run
# ===========================================================================
def live_overview() -> None:
    st.subheader("Current state — as of the last run")
    if last_run:
        st.caption(
            f"As of **{last_run['run_date']} {last_run['run_slot']}** (finished "
            f"{last_run['finished_at']}) · provider {last_run['provider']} · "
            f"{last_run['new_picks']} new picks · {last_run['exits']} exits"
        )

    equity_row = db.get_latest_equity_row(conn)
    book = db.get_paper_book(conn)
    active_picks = rows_to_df(db.get_active_picks(conn))
    open_pos = rows_to_df(db.get_open_paper_positions(conn))
    if equity_row and book:
        total_return_pct = (equity_row["equity"] - book["starting_cash"]) / book["starting_cash"] * 100
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Book Equity", f"₹{equity_row['equity']:,.0f}", f"{total_return_pct:+.2f}%")
        c2.metric("Unrealized P&L", f"₹{equity_row['unrealized_pnl']:+,.0f}")
        c3.metric("Open Positions", f"{equity_row['open_positions']}")
        c4.metric("Active Picks", f"{len(active_picks)}")
        st.caption("Performance history and backtests are under the **Analysis** view.")

    st.subheader("Open Paper Positions")
    if not open_pos.empty:
        st.dataframe(open_pos[["commodity", "direction", "strategy", "lots",
                               "trade_symbol", "entry_fill_price", "margin_blocked",
                               "target_price", "stop_price", "entry_date"]],
                     width="stretch", hide_index=True)
    else:
        st.caption("No open paper positions.")

    st.subheader("Active Picks")
    if not active_picks.empty:
        st.dataframe(active_picks[["commodity", "direction", "channel", "entry_price",
                                   "target_price", "stop_price", "rsi_at_entry",
                                   "entry_date", "rationale"]],
                     width="stretch", hide_index=True)
    else:
        st.caption("No active picks.")


def live_macro_events() -> None:
    st.subheader("Macro Context")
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

    st.subheader("Tagged Commodity Events")
    events = rows_to_df(db.get_recent_events(conn, limit=30))
    if not events.empty:
        st.dataframe(events[["date", "run_slot", "commodity", "event_type",
                             "direction_hint", "confidence", "note"]],
                     width="stretch", hide_index=True)
    else:
        st.caption("No events tagged yet (populated on anchor runs with LLM sentiment).")


def _render_strategy_ledger() -> None:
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
            "Variant": key, "Channel": s["channel"], "Closed": stats["closed"],
            "Win Rate %": round(stats["win_rate"], 1),
            "Realized P&L": round(stats["realized_pnl"], 0),
            "Profit Factor": _pf(stats["profit_factor"]),
            "Capital Weight %": round(weights.get(key, 0.0), 1),
            "Origin": s["origin"], "Graduate": "🏆" if s["graduate_candidate"] else "",
        })
    ledger_df = (pd.DataFrame(ledger_rows).sort_values(["Channel", "Variant"])
                 if ledger_rows else pd.DataFrame())
    st.dataframe(ledger_df, width="stretch", hide_index=True)
    retired = rows_to_df([s for s in db.get_all_strategies(conn) if s["status"] == "RETIRED"])
    if not retired.empty:
        with st.expander(f"Retired variants ({len(retired)})"):
            st.dataframe(retired[["channel", "variant_key", "retired_at", "retired_reason",
                                  "parent_variant_key"]], width="stretch", hide_index=True)


# ===========================================================================
# 📜 HISTORICAL
# ===========================================================================
def render_historical() -> None:
    st.caption("Everything over time — equity curve, run log, and every closed trade.")

    st.header("Equity Curve")
    equity_curve = rows_to_df(db.get_equity_curve(conn))
    if not equity_curve.empty:
        equity_curve["run"] = equity_curve["date"] + " " + equity_curve["run_slot"]
        st.line_chart(equity_curve.set_index("run")[["equity", "cash"]])
        st.caption(f"{len(equity_curve)} equity points logged · "
                   f"{equity_curve['date'].min()} → {equity_curve['date'].max()}")
    else:
        st.info("Equity curve appears after a couple of runs.")

    st.header("Run Log")
    runs = rows_to_df(conn.execute(
        "SELECT run_date, run_slot, provider, commodities_scanned, new_picks, "
        "exits, warnings, started_at, finished_at FROM run_log "
        "ORDER BY id DESC LIMIT 200").fetchall())
    if not runs.empty:
        st.dataframe(runs, width="stretch", hide_index=True, height=280)
    else:
        st.caption("No runs logged yet.")

    st.header("All Closed Picks")
    closed = rows_to_df(conn.execute(
        "SELECT commodity, direction, channel, status, entry_date, exit_date, "
        "entry_price, exit_price, exit_reason FROM picks WHERE status != 'ACTIVE' "
        "ORDER BY exit_date DESC, id DESC").fetchall())
    if not closed.empty:
        sign = closed["direction"].map(lambda d: 1 if d == "LONG" else -1)
        closed["pnl_%"] = ((closed["exit_price"] - closed["entry_price"])
                           / closed["entry_price"] * 100 * sign).round(2)
        st.dataframe(closed, width="stretch", hide_index=True, height=320)
    else:
        st.caption("No closed picks yet.")

    st.header("All Closed Paper Trades")
    closed_paper = rows_to_df(conn.execute(
        "SELECT commodity, direction, strategy, lots, entry_date, exit_date, "
        "entry_fill_price, exit_fill_price, realized_pnl, exit_reason "
        "FROM paper_positions WHERE status='CLOSED' ORDER BY exit_date DESC, id DESC"
    ).fetchall())
    if not closed_paper.empty:
        st.dataframe(closed_paper, width="stretch", hide_index=True, height=320)
    else:
        st.caption("No closed paper trades yet.")

    st.header("Tracking History")
    st.caption("Per-run snapshot of every pick and paper position (tracking_log).")
    track = rows_to_df(conn.execute(
        "SELECT date, run_slot, kind, commodity, channel, direction, price, "
        "return_pct, sentiment, note FROM tracking_log ORDER BY date DESC, "
        "run_slot DESC, kind, commodity LIMIT 500").fetchall())
    if not track.empty:
        st.dataframe(track, width="stretch", hide_index=True, height=360)
    else:
        st.caption("No tracking history yet.")


# ===========================================================================
# 📊 OVERALL SUMMARY
# ===========================================================================
def render_summary() -> None:
    st.caption("Aggregate analytics — realized P&L, per-strategy and per-commodity attribution.")

    book = db.get_paper_book(conn)
    eq = db.get_latest_equity_row(conn)
    pick_stats = db.get_closed_picks_stats(conn)
    realized_cum = db.get_realized_pnl_cum(conn)

    st.header("Headline")
    c1, c2, c3, c4 = st.columns(4)
    if eq and book:
        c1.metric("Book Equity", f"₹{eq['equity']:,.0f}",
                  f"{(eq['equity'] / book['starting_cash'] - 1) * 100:+.2f}%")
    else:
        c1.metric("Book Equity", "-")
    c2.metric("Realized P&L (cum)", f"₹{realized_cum:+,.0f}")
    c3.metric("Closed Picks", f"{pick_stats['closed']}",
              f"{pick_stats['win_rate']:.0f}% win" if pick_stats["closed"] else None)
    c4.metric("Avg Win / Avg Loss",
              f"{pick_stats['avg_win']:+.2f}% / {pick_stats['avg_loss']:+.2f}%"
              if pick_stats["closed"] else "-")

    st.header("Per-Strategy Attribution (paper book)")
    st.caption("Realized performance of every strategy variant over the live paper book.")
    ledger = db.get_strategy_ledger_stats(conn)
    if ledger:
        rows = [{
            "Strategy": k, "Closed": v["closed"], "Wins": v["wins"],
            "Win Rate %": round(v["win_rate"], 1),
            "Profit Factor": _pf(v["profit_factor"]),
            "Realized P&L": round(v["realized_pnl"], 0),
        } for k, v in ledger.items()]
        df = pd.DataFrame(rows).sort_values("Realized P&L", ascending=False)
        st.dataframe(df, width="stretch", hide_index=True)
        chart = df[df["Closed"] > 0].set_index("Strategy")["Realized P&L"]
        if not chart.empty:
            st.bar_chart(chart)
    else:
        st.caption("No closed paper trades yet — attribution appears once trades close.")

    st.header("Per-Commodity Attribution (closed picks)")
    rows = conn.execute(
        """SELECT commodity, direction, entry_price, exit_price FROM picks
           WHERE status != 'ACTIVE' AND exit_price IS NOT NULL""").fetchall()
    if rows:
        agg: dict[str, dict] = {}
        for r in rows:
            sign = 1 if r["direction"] == "LONG" else -1
            pnl = sign * (r["exit_price"] - r["entry_price"]) / r["entry_price"] * 100
            a = agg.setdefault(r["commodity"], {"trades": 0, "wins": 0, "sum": 0.0})
            a["trades"] += 1
            a["wins"] += 1 if pnl > 0 else 0
            a["sum"] += pnl
        df = pd.DataFrame([{
            "Commodity": c, "Trades": a["trades"],
            "Win Rate %": round(a["wins"] / a["trades"] * 100, 1),
            "Total P&L %": round(a["sum"], 2),
            "Avg P&L %": round(a["sum"] / a["trades"], 2),
        } for c, a in agg.items()]).sort_values("Total P&L %", ascending=False)
        st.dataframe(df, width="stretch", hide_index=True)
        st.bar_chart(df.set_index("Commodity")["Total P&L %"])
        best, worst = df.iloc[0], df.iloc[-1]
        st.caption(f"Best: **{best['Commodity']}** ({best['Total P&L %']:+.1f}%) · "
                   f"Worst: **{worst['Commodity']}** ({worst['Total P&L %']:+.1f}%)")
    else:
        st.caption("No closed picks yet.")

    st.header("Exit-Reason Breakdown")
    reasons = conn.execute(
        "SELECT status, COUNT(*) n FROM picks WHERE status != 'ACTIVE' GROUP BY status"
    ).fetchall()
    if reasons:
        st.bar_chart(pd.DataFrame([dict(r) for r in reasons]).set_index("status")["n"])
    else:
        st.caption("No closed picks yet.")


# ===========================================================================
# 🔬 BACKTEST
# ===========================================================================
def _launch_backtest(period: str, note: str | None = None) -> None:
    """Kick off run_backtest.py over `period` in the background."""
    import subprocess
    import sys
    cmd = [sys.executable, "run_backtest.py", "--period", period]
    if note:
        cmd += ["--note", note]
    try:
        subprocess.Popen(cmd, cwd=str(config.PROJECT_ROOT),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        st.success(f"Backtest started over **{period}** of history in the "
                   "background. It simulates every channel + discovered EXPR "
                   "variant — refresh in ~1–2 minutes to see the new run below.")
    except Exception as exc:
        st.error(f"Could not launch backtest: {exc}")


def render_backtest() -> None:
    st.caption("Walk-forward strategy comparison over historical data (run_backtest.py). "
               "Discovered EXPR strategies are auto-backtested at registration; this "
               "runs a fresh full-fleet backtest on demand.")

    col_period, col_btn = st.columns([1, 2])
    period = col_period.selectbox(
        "History period", ["6mo", "1y", "2y", "3y", "5y", "max"],
        index=1, help="How much daily history to fetch and simulate over.")
    if col_btn.button(f"▶️ Run a fresh backtest ({period})"):
        _launch_backtest(period, note=f"dashboard {period}")

    runs = db.get_backtest_runs(conn, limit=30)
    if not runs:
        st.info("No backtest has been run yet — click **Run a fresh backtest now** "
                "above, or run `.venv\\Scripts\\python.exe run_backtest.py`. "
                "It fetches a year of daily history and simulates every strategy "
                "channel (both directions) over it.")
        return

    labels = {f"#{r['id']} · {r['data_from']}→{r['data_to']} · {r['provider']} "
              f"· {r['note'] or 'no note'}": r["id"] for r in runs}
    chosen = st.selectbox("Backtest run", list(labels))
    run_id = labels[chosen]
    run = next(r for r in runs if r["id"] == run_id)
    risk_frac = run["risk_frac"] or (config.PAPER_RISK_PCT_PER_TRADE / 100.0)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Window", f"{run['bars']} bars")
    c2.metric("Commodities", f"{run['commodities']}")
    c3.metric("Round-trip cost", f"{run['cost_pct']:.3f}%")
    c4.metric("Data", f"{run['data_from']} → {run['data_to']}")
    st.caption(f"Provider {run['provider']} · risk/trade {risk_frac * 100:.1f}% "
               "(for compounded equity) · sentiment neutral, toggles off, NEWS excluded "
               "(sentiment-driven).")

    channel_stats = rows_to_df(db.get_backtest_stats(conn, run_id, scope="CHANNEL"))
    overall = db.get_backtest_stats(conn, run_id, scope="OVERALL")
    overall = dict(overall[0]) if overall else {}

    if channel_stats.empty:
        st.warning("This run recorded no channel stats.")
        return

    # ---- ranking / winner -------------------------------------------------
    ranked = channel_stats[channel_stats["trades"] > 0].sort_values(
        "total_return_pct", ascending=False).reset_index(drop=True)
    if not ranked.empty:
        win = ranked.iloc[0]
        st.success(f"🏆 **Best strategy: {win['name']}** — "
                   f"{win['total_return_pct']:+.1f}% total return over "
                   f"{int(win['trades'])} trades · win rate {win['win_rate']:.0f}% · "
                   f"profit factor {_pf(win['profit_factor'])}")

    st.header("Strategy Channel Ranking")
    show = ranked.rename(columns={
        "name": "Channel", "trades": "Trades", "win_rate": "Win %",
        "profit_factor": "PF", "expectancy_pct": "Expectancy %",
        "total_return_pct": "Total Return %", "avg_r": "Avg R", "total_r": "Total R",
        "max_drawdown_pct": "Max DD %", "avg_bars_held": "Avg Hold",
        "long_trades": "Longs", "short_trades": "Shorts",
        "compounded_return_pct": "Compounded %",
    })
    cols = ["Channel", "Trades", "Longs", "Shorts", "Win %", "PF", "Expectancy %",
            "Total Return %", "Total R", "Compounded %", "Max DD %", "Avg Hold"]
    disp = show[cols].copy()
    for c in ["Win %", "PF", "Expectancy %", "Total Return %", "Total R",
              "Compounded %", "Max DD %", "Avg Hold"]:
        disp[c] = disp[c].round(2)
    st.dataframe(disp, width="stretch", hide_index=True)
    st.bar_chart(ranked.set_index("name")["total_return_pct"])

    o1, o2, o3, o4 = st.columns(4)
    o1.metric("Fleet trades", f"{int(overall.get('trades', 0))}")
    o2.metric("Fleet win rate", f"{overall.get('win_rate', 0):.0f}%")
    o3.metric("Fleet profit factor", f"{_pf(overall.get('profit_factor'))}")
    o4.metric("Fleet total return", f"{overall.get('total_return_pct', 0):+.1f}%")

    # ---- per-channel equity curves ---------------------------------------
    st.header("Compounded Equity Curves by Channel")
    st.caption(f"Each trade grows equity by R × {risk_frac * 100:.1f}% "
               "(fixed fractional risk). Indexed to 100 at the start.")
    trades = rows_to_df(db.get_backtest_trades(conn, run_id))
    if not trades.empty:
        trades_sorted = trades.sort_values(["exit_date", "entry_date"])
        curves = {}
        for ch, grp in trades_sorted.groupby("channel"):
            eq, series = 100.0, [100.0]
            for r in grp["r_multiple"]:
                eq *= (1 + r * risk_frac)
                series.append(eq)
            curves[ch] = pd.Series(series).reset_index(drop=True)
        curve_df = pd.DataFrame(dict(sorted(
            curves.items(), key=lambda kv: kv[1].iloc[-1], reverse=True)))
        st.line_chart(curve_df)

    # ---- per-commodity ----------------------------------------------------
    st.header("Per-Commodity Performance")
    commodity_stats = rows_to_df(db.get_backtest_stats(conn, run_id, scope="COMMODITY"))
    if not commodity_stats.empty:
        cs = commodity_stats[commodity_stats["trades"] > 0].sort_values(
            "total_return_pct", ascending=False)
        cs_show = cs.rename(columns={
            "name": "Commodity", "trades": "Trades", "win_rate": "Win %",
            "profit_factor": "PF", "total_return_pct": "Total Return %",
            "expectancy_pct": "Expectancy %", "max_drawdown_pct": "Max DD %",
        })[["Commodity", "Trades", "Win %", "PF", "Expectancy %",
            "Total Return %", "Max DD %"]].round(2)
        st.dataframe(cs_show, width="stretch", hide_index=True)
        st.bar_chart(cs.set_index("name")["total_return_pct"])

    # ---- trade blotter ----------------------------------------------------
    st.header("Trade Blotter")
    if not trades.empty:
        ch_options = ["(all)"] + sorted(trades["channel"].unique())
        pick = st.selectbox("Filter by channel", ch_options)
        view = trades if pick == "(all)" else trades[trades["channel"] == pick]
        view = view.sort_values(["exit_date", "entry_date"], ascending=False)
        st.dataframe(
            view[["channel", "commodity", "direction", "entry_date", "entry_price",
                  "exit_date", "exit_price", "status", "bars_held", "risk_pct",
                  "pnl_pct", "r_multiple"]],
            width="stretch", hide_index=True, height=420)
        st.caption(f"{len(view)} trades shown.")


# ===========================================================================
# 🟢 LIVE (real) — real-money trading readiness & gate. Inactive in v1.
# ===========================================================================
def live_readiness() -> None:
    st.caption("Real orders route through the broker only for variants that "
               "**graduate** off the paper book. This is the path from paper → real.")
    ledger = db.get_strategy_ledger_stats(conn)
    active = [s for ch in (*config.EVOLVING_CHANNELS, "NEWS")
              for s in db.get_active_strategies(conn, channel=ch)]
    graduated = [s for s in active if s["graduate_candidate"]]

    c1, c2, c3 = st.columns(3)
    c1.metric("Real orders", "OFF" if not config.PLACE_ORDER_ENABLED else "ON ⚠️")
    c2.metric("Graduated variants", f"{len(graduated)}",
              help=f"≥{config.STRATEGY_GRADUATE_WIN_RATE:.0f}% win over "
                   f"{config.STRATEGY_GRADUATE_MIN_TRADES}+ trades, positive P&L")
    c3.metric("Variants tracked", f"{len(active)}")

    if not config.PLACE_ORDER_ENABLED:
        st.info("Real trading is **disabled** in v1 (`PLACE_ORDER_ENABLED=False`). "
                "When enabled, only graduated variants (below) may place live orders "
                "via `mcxbot/broker.py`; everything else keeps paper-trading. "
                "Once live, this view will show real broker positions and orders.")
    else:
        st.warning("⚠️ Real order placement is ENABLED — graduated variants can "
                   "route live orders.")

    st.subheader("Graduation Readiness")
    st.caption(f"Graduate at ≥{config.STRATEGY_GRADUATE_WIN_RATE:.0f}% win rate over "
               f"{config.STRATEGY_GRADUATE_MIN_TRADES}+ closed trades with positive "
               "realized P&L.")

    def _status(s, st_row) -> str:
        if s["graduate_candidate"]:
            return "🏆 Graduated (allowlisted)"
        closed = st_row["closed"]
        if closed < config.STRATEGY_GRADUATE_MIN_TRADES:
            return f"⏳ {config.STRATEGY_GRADUATE_MIN_TRADES - closed} more trades"
        if st_row["win_rate"] < config.STRATEGY_GRADUATE_WIN_RATE:
            return f"❌ win rate {st_row['win_rate']:.0f}% < {config.STRATEGY_GRADUATE_WIN_RATE:.0f}%"
        if st_row["realized_pnl"] <= 0:
            return "❌ realized P&L not positive"
        return "✅ eligible (pending flag)"

    rows = []
    for s in active:
        stt = ledger.get(s["variant_key"], {"closed": 0, "win_rate": 0.0,
                                            "realized_pnl": 0.0, "profit_factor": None})
        rows.append({
            "Variant": s["variant_key"], "Channel": s["channel"],
            "Closed": stt["closed"], "Win Rate %": round(stt["win_rate"], 1),
            "Profit Factor": _pf(stt["profit_factor"]),
            "Realized P&L": round(stt["realized_pnl"], 0),
            "Status": _status(s, stt),
        })
    df = (pd.DataFrame(rows).sort_values(["Closed", "Win Rate %"], ascending=False)
          if rows else pd.DataFrame())
    st.dataframe(df, width="stretch", hide_index=True)


def live_broker_gate() -> None:
    st.caption("Broker wiring and the hard gate that guards real order placement.")
    dhan = config.dhan_settings()
    fyers = config.fyers_settings()

    c1, c2, c3 = st.columns(3)
    c1.metric("Order gate", "CLOSED (safe)" if not config.PLACE_ORDER_ENABLED else "OPEN ⚠️")
    c2.metric("Dhan broker creds",
              "configured" if dhan["client_id"] and dhan["access_token"] else "missing")
    c3.metric("Fyers (data)",
              "configured" if fyers["app_id"] and fyers["secret_id"] else "missing")

    st.markdown(
        f"""
- **`PLACE_ORDER_ENABLED`** = `{config.PLACE_ORDER_ENABLED}` — the single hard gate.
  While `False`, `mcxbot/broker.py` never sends a real order.
- Real routing target: **Dhan** (`{config.DHAN_API_BASE}`).
- Allowlist: only `graduate_candidate = 1` variants may route live (see **Readiness**).
- **Fyers** provides free MCX market data; it is *not* an order-routing broker here.
"""
    )
    if not (dhan["client_id"] and dhan["access_token"]):
        st.caption("Dhan credentials are not set — real routing can't be wired until "
                   "`DHAN_CLIENT_ID` / `DHAN_ACCESS_TOKEN` are in `.env` and a variant graduates.")


# ---------------------------------------------------------------------------
# Dispatch — sidebar picks Live/Paper/Analysis; a top tab bar holds the views
# ---------------------------------------------------------------------------
def render_fleet_analysis() -> None:
    st.header("🧬 Complete Fleet Analysis")
    st.caption("Every active strategy across all channels (including discovered "
               "EXPR variants), ranked by paper P&L. Discovered/bred strategies "
               "are auto-backtested at registration; all then compete on live "
               "paper trades and graduate (🎓) at ≥50 trades & ≥55% win rate.")

    active = db.get_active_strategies(conn)
    stats = db.get_strategy_ledger_stats(conn)
    try:
        weights = strategy_engine.current_capital_weights(conn)
    except Exception:
        weights = {}

    rows = []
    for s in active:
        vk = s["variant_key"]
        st_ = stats.get(vk, {})
        direction, expr = "", ""
        if s["channel"] == "EXPR" and s["params_json"]:
            try:
                spec = json.loads(s["params_json"])
                direction, expr = spec.get("direction", ""), spec.get("entry_expr", "")
            except Exception:
                pass
        rows.append({
            "channel": s["channel"], "variant": vk, "dir": direction,
            "origin": s["origin"], "trades": st_.get("closed", 0),
            "win%": round(st_.get("win_rate", 0.0)), "PF": _pf(st_.get("profit_factor")),
            "realized_pnl": round(st_.get("realized_pnl", 0.0)),
            "weight%": round(weights.get(vk, 0.0), 1),
            "grad": "🎓" if s["graduate_candidate"] else "",
            "entry_expr": expr,
        })
    df = pd.DataFrame(rows)
    if df.empty:
        st.info("No active strategies yet.")
        return

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Active strategies", len(df))
    c2.metric("Channels", df["channel"].nunique())
    c3.metric("Tested (≥1 trade)", int((df["trades"] > 0).sum()))
    c4.metric("Graduate candidates", int((df["grad"] == "🎓").sum()))

    st.subheader("Roll-up by channel")
    roll = (df.groupby("channel")
            .agg(variants=("variant", "count"), trades=("trades", "sum"),
                 realized_pnl=("realized_pnl", "sum"))
            .reset_index().sort_values("realized_pnl", ascending=False))
    st.dataframe(roll, use_container_width=True, hide_index=True)

    st.subheader("All active variants (ranked by paper P&L)")
    df = df.sort_values(["realized_pnl", "trades"], ascending=False)
    st.dataframe(df, use_container_width=True, hide_index=True)


def render_discovery() -> None:
    st.header("🔬 Strategy Discovery & Synthesis")
    st.caption(
        "Strategies found on the web (two lanes: top/proven + latest/emerging) "
        "and bred by the genetic mixer, expressed as safe whitelist-only "
        "expressions (EXPR channel). Every candidate must clear the out-of-sample "
        "backtest gate before it trades. Discovery proposes; paper trades judge.")

    expr = rows_to_df(conn.execute(
        "SELECT variant_key, origin, params_json, created_at FROM strategies "
        "WHERE channel='EXPR' AND status='ACTIVE' ORDER BY id DESC").fetchall())
    log = rows_to_df(conn.execute(
        "SELECT date, kind, origin, name, direction, entry_expr, needs_indicator, "
        "gate_reason, gate_trades, gate_oos_pf, variant_key FROM discovery_log "
        "ORDER BY id DESC LIMIT 300").fetchall())

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Active EXPR variants", len(expr))
    if not log.empty:
        c2.metric("Registered", int((log["kind"] == "REGISTERED").sum()))
        c3.metric("Rejected by gate", int((log["kind"] == "REJECTED").sum()))
        c4.metric("Flagged (need indicator)", int((log["kind"] == "FLAGGED").sum()))

    st.subheader("Live discovered strategies")
    if expr.empty:
        st.info("No discovered strategies yet — the daily pipeline registers "
                "gate-passing winners as it runs.")
    else:
        rows = []
        for _, r in expr.iterrows():
            try:
                spec = json.loads(r["params_json"]) if r["params_json"] else {}
            except Exception:
                spec = {}
            rows.append({"variant": r["variant_key"], "direction": spec.get("direction"),
                         "entry_expr": spec.get("entry_expr"), "source": r["origin"],
                         "since": r["created_at"]})
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    st.subheader("Discovery log — registered / rejected / flagged")
    if log.empty:
        st.info("Nothing logged yet. The pipeline runs once/day on anchor runs.")
    else:
        st.dataframe(log, use_container_width=True, hide_index=True)
        flagged = log[log["kind"] == "FLAGGED"]
        if not flagged.empty:
            st.subheader("🚩 Needs indicators we don't compute (human review)")
            st.caption("Published strategies that require data the bot doesn't "
                       "have (COT, term structure, seasonality, ...). Not auto-run.")
            st.dataframe(flagged[["date", "name", "needs_indicator", "origin"]],
                         use_container_width=True, hide_index=True)


if view.startswith("🟢"):
    st.title("🟢 Live — real trading")
    tab_ready, tab_broker = st.tabs(["Readiness", "Broker & Gate"])
    with tab_ready:
        live_readiness()
    with tab_broker:
        live_broker_gate()
elif view.startswith("📝"):
    st.title("📝 Paper — running now")
    tab_overview, tab_macro, tab_fleet = st.tabs(
        ["Overview", "Macro & Events", "Strategy Fleet"])
    with tab_overview:
        live_overview()
    with tab_macro:
        live_macro_events()
    with tab_fleet:
        st.subheader("Strategy Fleet (active variants)")
        _render_strategy_ledger()
else:
    st.title("📊 Analysis")
    tab_fleet, tab_summary, tab_history, tab_backtest, tab_discovery = st.tabs(
        ["🧬 Fleet", "Summary", "History", "Backtest", "🔬 Discovery"])
    with tab_fleet:
        render_fleet_analysis()
    with tab_summary:
        render_summary()
    with tab_history:
        render_historical()
    with tab_backtest:
        render_backtest()
    with tab_discovery:
        render_discovery()

conn.close()
