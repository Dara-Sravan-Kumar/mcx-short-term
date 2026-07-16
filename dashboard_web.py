"""Read-only web dashboard for MCXBot — TWO top-level views over the same
SQLite state, each with its own neatly-organised tab bar:

  🟢 Live (real) — REAL-money trading. Off in v1 (PLACE_ORDER_ENABLED=False):
                   real orders route through mcxbot/broker.py only for strategy
                   variants that graduate off the paper book. Tabs: Readiness,
                   Broker & Gate.
  📝 Paper       — the paper book. Tabs:
                     • Summary    — realized & unrealized P&L headline + events
                                    on the commodities you currently hold.
                     • Open Book  — every open position with margin blocked,
                                    current price, and current P&L.
                     • Closed Book— realized trades + attribution.
                     • Fleet      — the complete strategy-fleet analysis.
                     • Events     — macro context + all tagged events analysis.
                     • History    — equity curve, run log, tracking.
                     • Backtest   — walk-forward strategy comparison.
                     • Discovery  — discovered/bred strategies.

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
    ["🟢 Live (real)", "📝 Paper"],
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
    st.dataframe(roll, width="stretch", hide_index=True)

    st.subheader("All active variants (ranked by paper P&L)")
    df = df.sort_values(["realized_pnl", "trades"], ascending=False)
    st.dataframe(df, width="stretch", hide_index=True)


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
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    st.subheader("Discovery log — registered / rejected / flagged")
    if log.empty:
        st.info("Nothing logged yet. The pipeline runs once/day on anchor runs.")
    else:
        st.dataframe(log, width="stretch", hide_index=True)
        flagged = log[log["kind"] == "FLAGGED"]
        if not flagged.empty:
            st.subheader("🚩 Needs indicators we don't compute (human review)")
            st.caption("Published strategies that require data the bot doesn't "
                       "have (COT, term structure, seasonality, ...). Not auto-run.")
            st.dataframe(flagged[["date", "name", "needs_indicator", "origin"]],
                         width="stretch", hide_index=True)


# ===========================================================================
# 📝 PAPER — Summary / Open Book / Closed Book (the reorganised core)
# ===========================================================================
def _num(df: pd.DataFrame, col: str) -> pd.Series:
    """Numeric view of a column that may be missing or all-NULL (fresh book)."""
    if col not in df.columns:
        return pd.Series([float("nan")] * len(df), index=df.index)
    return pd.to_numeric(df[col], errors="coerce")


def _fyers_connection() -> tuple[bool, str]:
    """Read-only Fyers login status for the Summary banner. Mirrors EXACTLY the
    condition data_providers.fyers._ensure_token uses to decide a run is live
    (token cached AND issued today AND access_token present) — so this banner can
    never disagree with the book's actual freeze behaviour. Pure display; it
    reads the token file and changes no logic."""
    from datetime import datetime

    from dotenv import load_dotenv

    from mcxbot.data_providers import fyers as _fy
    # The dashboard launcher (run_dashboard.ps1) does NOT load .env, so
    # FYERS_TOKEN_PATH would be unset here and token_cache_path() would fall
    # back to the wrong local file. Load .env first (idempotent, never
    # overrides already-set vars) so we resolve the SAME shared token the bot
    # reads at run time.
    load_dotenv(config.PROJECT_ROOT / ".env")
    cache = _fy.load_token_cache()
    today = datetime.now().strftime("%Y-%m-%d")
    if cache and cache.get("access_token") and cache.get("issued") == today:
        return True, f"token issued {cache['issued']}"
    if cache and cache.get("access_token"):
        return False, f"stale — last login {cache.get('issued') or '?'}"
    return False, "no token cached"


def _fyers_banner() -> None:
    ok, detail = _fyers_connection()
    if ok:
        st.success(f"🟢 **Connected to Fyers** — {detail}. Runs book on real "
                   "MCX data.")
    else:
        st.error(f"🔴 **Not connected to Fyers** — {detail}. Double-click the "
                 "Desktop “MCXBot Fyers Login” shortcut; the paper book stays "
                 "frozen (proxy runs don't book) until you log in.")


def paper_summary() -> None:
    _fyers_banner()
    st.subheader("Paper book — summary")
    book = db.get_paper_book(conn)
    eq = db.get_latest_equity_row(conn)
    realized_cum = db.get_realized_pnl_cum(conn)
    open_pos = rows_to_df(db.get_open_paper_positions(conn))
    paper_stats = db.get_paper_stats(conn)
    total_closed = sum(v["closed"] for v in paper_stats.values())
    total_wins = sum(v["wins"] for v in paper_stats.values())
    win_rate = (total_wins / total_closed * 100) if total_closed else 0.0
    unreal = eq["unrealized_pnl"] if eq else 0.0

    c1, c2, c3, c4, c5 = st.columns(5)
    if eq and book:
        c1.metric("Book Equity", f"₹{eq['equity']:,.0f}",
                  f"{(eq['equity'] / book['starting_cash'] - 1) * 100:+.2f}%")
    elif book:
        c1.metric("Book Equity", f"₹{book['cash']:,.0f}")
    else:
        c1.metric("Book Equity", "-")
    c2.metric("Realized P&L (cum)", f"₹{realized_cum:+,.0f}")
    c3.metric("Unrealized P&L", f"₹{unreal:+,.0f}")
    c4.metric("Open Positions", f"{len(open_pos)}")
    c5.metric("Closed Trades", f"{total_closed}",
              f"{win_rate:.0f}% win" if total_closed else None)

    if book:
        margin = eq["margin_blocked"] if eq else 0.0
        st.caption(f"Starting ₹{book['starting_cash']:,.0f} · Cash "
                   f"₹{book['cash']:,.0f} · Margin blocked ₹{margin:,.0f}"
                   + (f" · marked {eq['date']} {eq['run_slot']}" if eq else ""))

    st.subheader("📰 Events on commodities you hold")
    if open_pos.empty:
        st.caption("Flat — no open positions, so no holding-specific events.")
    else:
        held = set(open_pos["commodity"])
        events = rows_to_df(db.get_recent_events(conn, limit=100))
        ev = (events[events["commodity"].isin(held)]
              if not events.empty else pd.DataFrame())
        if not ev.empty:
            st.dataframe(ev[["date", "run_slot", "commodity", "event_type",
                             "direction_hint", "confidence", "note"]].head(20),
                         width="stretch", hide_index=True)
        else:
            st.caption("No tagged events for currently held commodities. "
                       "Full events analysis is in the **Events** tab.")

    st.subheader("Open positions at a glance")
    if open_pos.empty:
        st.caption("Flat — new positions book on the next real-MCX (Fyers) run.")
    else:
        g = open_pos.copy()
        g["Current"] = _num(g, "last_ltp")
        g["Current P&L"] = _num(g, "last_unrealized")
        rename = {"commodity": "Commodity", "direction": "Dir", "strategy": "Strategy",
                  "lots": "Lots", "margin_blocked": "Margin ₹", "entry_fill_price": "Entry"}
        glance = g.rename(columns=rename)[
            [v for v in rename.values() if v in g.rename(columns=rename).columns]
            + ["Current", "Current P&L"]]
        st.dataframe(glance, width="stretch", hide_index=True)
        st.caption("Detailed margin / price / P&L is in the **Open Book** tab.")


def paper_open_book() -> None:
    st.subheader("Open Book — live positions")
    st.caption("Every open paper position with margin blocked, current price and "
               "current unrealized P&L (marked on the last real-MCX run).")
    open_pos = rows_to_df(db.get_open_paper_positions(conn))
    if open_pos.empty:
        st.info("Flat — no open paper positions. New positions book on the next "
                "real-MCX (Fyers) run; proxy runs no longer book trades.")
        return

    df = open_pos.copy()
    sign = df["direction"].map(lambda d: 1 if d == "LONG" else -1)
    ltp = _num(df, "last_ltp")
    df["Current Price"] = ltp
    df["Current P&L ₹"] = _num(df, "last_unrealized")
    df["P&L %"] = ((ltp - df["entry_fill_price"]) / df["entry_fill_price"] * 100 * sign).round(2)
    df["To Target %"] = (sign * (df["target_price"] - ltp) / ltp * 100).round(2)
    df["To Stop %"] = (sign * (df["stop_price"] - ltp) / ltp * 100).round(2)

    show = df.rename(columns={
        "commodity": "Commodity", "direction": "Dir", "strategy": "Strategy",
        "lots": "Lots", "lot_desc": "Lot", "trade_symbol": "Symbol",
        "margin_blocked": "Margin ₹", "entry_fill_price": "Entry",
        "target_price": "Target", "stop_price": "Stop", "entry_date": "Since",
        "last_marked_at": "Marked",
    })
    cols = ["Commodity", "Dir", "Strategy", "Lots", "Lot", "Margin ₹", "Entry",
            "Current Price", "Current P&L ₹", "P&L %", "Target", "To Target %",
            "Stop", "To Stop %", "Since", "Marked"]
    cols = [c for c in cols if c in show.columns]
    st.dataframe(show[cols], width="stretch", hide_index=True)

    total_margin = float(_num(df, "margin_blocked").sum())
    total_pnl = _num(df, "last_unrealized").sum()
    m1, m2, m3 = st.columns(3)
    m1.metric("Total Margin Blocked", f"₹{total_margin:,.0f}")
    m2.metric("Total Current P&L",
              f"₹{total_pnl:+,.0f}" if pd.notna(total_pnl) else "— (awaiting MCX run)")
    m3.metric("Open Positions", f"{len(df)}")
    if _num(df, "last_ltp").isna().all():
        st.caption("⏳ Current price / P&L show once the next **real-MCX (Fyers)** "
                   "run marks these positions.")


def paper_closed_book() -> None:
    st.subheader("Closed Book — realized trades")
    closed = rows_to_df(conn.execute(
        "SELECT commodity, direction, strategy, lots, entry_date, exit_date, "
        "entry_fill_price, exit_fill_price, realized_pnl, exit_reason "
        "FROM paper_positions WHERE status='CLOSED' ORDER BY exit_date DESC, id DESC"
    ).fetchall())
    if closed.empty:
        st.info("No closed paper trades yet.")
        return

    n = len(closed)
    wins = int((closed["realized_pnl"] > 0).sum())
    total = float(closed["realized_pnl"].sum())
    avg_win = closed.loc[closed["realized_pnl"] > 0, "realized_pnl"].mean()
    avg_loss = closed.loc[closed["realized_pnl"] <= 0, "realized_pnl"].mean()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Closed Trades", f"{n}", f"{wins / n * 100:.0f}% win")
    c2.metric("Total Realized P&L", f"₹{total:+,.0f}")
    c3.metric("Avg Win", f"₹{avg_win:+,.0f}" if wins else "-")
    c4.metric("Avg Loss", f"₹{avg_loss:+,.0f}" if n - wins else "-")

    st.dataframe(closed, width="stretch", hide_index=True, height=340)

    st.subheader("Per-commodity (realized paper P&L)")
    agg = (closed.assign(win=(closed["realized_pnl"] > 0).astype(int))
           .groupby("commodity")
           .agg(Trades=("realized_pnl", "count"), Wins=("win", "sum"),
                **{"Realized ₹": ("realized_pnl", "sum")})
           .reset_index().rename(columns={"commodity": "Commodity"}))
    agg["Win %"] = (agg["Wins"] / agg["Trades"] * 100).round(1)
    agg = agg.sort_values("Realized ₹", ascending=False)
    st.dataframe(agg[["Commodity", "Trades", "Win %", "Realized ₹"]],
                 width="stretch", hide_index=True)
    st.bar_chart(agg.set_index("Commodity")["Realized ₹"])

    st.subheader("Exit-reason breakdown")
    reasons = (closed["exit_reason"].str.split(":").str[0].value_counts()
               .rename_axis("reason").reset_index(name="n"))
    if not reasons.empty:
        st.bar_chart(reasons.set_index("reason")["n"])


def paper_fleet() -> None:
    render_fleet_analysis()
    st.divider()
    st.subheader("Strategy ledger (active variants)")
    _render_strategy_ledger()


def paper_events() -> None:
    live_macro_events()


def paper_history() -> None:
    st.caption("Everything over time — equity curve, run log, and per-run tracking.")

    st.header("Equity Curve")
    equity_curve = rows_to_df(db.get_equity_curve(conn))
    if not equity_curve.empty:
        equity_curve["run"] = equity_curve["date"] + " " + equity_curve["run_slot"]
        st.line_chart(equity_curve.set_index("run")[["equity", "cash"]])
        st.caption(f"{len(equity_curve)} equity points · "
                   f"{equity_curve['date'].min()} → {equity_curve['date'].max()}")
    else:
        st.info("Equity curve appears after a couple of real-MCX runs.")

    st.header("Run Log")
    runs = rows_to_df(conn.execute(
        "SELECT run_date, run_slot, provider, commodities_scanned, new_picks, "
        "exits, warnings, started_at, finished_at FROM run_log "
        "ORDER BY id DESC LIMIT 200").fetchall())
    if not runs.empty:
        st.dataframe(runs, width="stretch", hide_index=True, height=280)
    else:
        st.caption("No runs logged yet.")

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


# ---------------------------------------------------------------------------
# Dispatch — sidebar picks Live/Paper; each view holds a neat tab bar
# ---------------------------------------------------------------------------
if view.startswith("🟢"):
    st.title("🟢 Live — real trading")
    tab_ready, tab_broker = st.tabs(["Readiness", "Broker & Gate"])
    with tab_ready:
        live_readiness()
    with tab_broker:
        live_broker_gate()
else:
    st.title("📝 Paper")
    (tab_summary, tab_open, tab_closed, tab_fleet, tab_events,
     tab_history, tab_backtest, tab_discovery) = st.tabs(
        ["Summary", "Open Book", "Closed Book", "🧬 Fleet", "📰 Events",
         "History", "Backtest", "🔬 Discovery"])
    with tab_summary:
        paper_summary()
    with tab_open:
        paper_open_book()
    with tab_closed:
        paper_closed_book()
    with tab_fleet:
        paper_fleet()
    with tab_events:
        paper_events()
    with tab_history:
        paper_history()
    with tab_backtest:
        render_backtest()
    with tab_discovery:
        render_discovery()

conn.close()
