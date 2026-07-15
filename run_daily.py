"""mcxbot run orchestrator — executed every 30 minutes during MCX hours.

Usage:
    python run_daily.py [--no-llm] [--no-discord] [--skip-news] [--top N] [--force]

--skip-news is for the half-hourly in-between runs (see run_mcxbot.ps1
-SkipNews): news fetch and fresh LLM sentiment are skipped entirely (the
anchor-slot sentiment cache still serves anything scored at the last anchor),
and the Discord report is only sent if something actually happened this run.
Exits, strategy-fleet evaluation, all channel scans (both directions), and
paper trading still run in full every invocation.

Pipeline:
    init db/paper book -> provider (Dhan if configured, else yfinance proxies)
    -> OHLCV in MCX-equivalent INR -> indicators (long+short fields) ->
    news (per-commodity + global) + LLM sentiment/event tagging (anchor-cached)
    -> exit evaluation of ACTIVE picks -> strategy fleet evaluation
    (retire/create/capital weights + macro context) -> NEWS scan -> 8 evolving
    channel scans x LONG/SHORT -> paper trading (lots + margin) ->
    rich dashboard -> Discord alerts -> run log
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

from dotenv import load_dotenv

import config
from mcxbot import (broker, dashboard, data_providers, db, discord_alerts,  # noqa: F401
                    discovery_pipeline, exits, market_calendar, news, paper,
                    postmortem, sentiment, signals, strategy_engine, web_dashboard)
from mcxbot.indicators import compute_snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description="MCX short-term commodity bot run")
    parser.add_argument("--no-llm", action="store_true",
                        help="skip Claude CLI sentiment (neutral scores)")
    parser.add_argument("--no-discord", action="store_true",
                        help="skip Discord alerts")
    parser.add_argument("--skip-news", action="store_true",
                        help="skip news fetch + fresh LLM sentiment (half-hourly runs); "
                             "Discord only sends if this run had actual activity")
    parser.add_argument("--top", type=int, default=None,
                        help="max new picks per channel variant")
    parser.add_argument("--force", action="store_true",
                        help="run even outside MCX market hours")
    args = parser.parse_args()

    load_dotenv(config.PROJECT_ROOT / ".env")

    now = market_calendar.now_ist()
    if not market_calendar.is_market_hours(now) and not args.force:
        print(f"MCX is closed ({now:%a %H:%M} IST) - skipping run. "
              "Use --force to run anyway.")
        return 0

    started_at = datetime.now().isoformat(timespec="seconds")
    run_date = market_calendar.today_ist()
    run_slot = market_calendar.run_slot_label(now)
    sentiment_key = market_calendar.sentiment_cache_key(now)
    warnings: list[str] = []

    conn = db.connect()
    if db.ensure_paper_book(conn):
        print(f"Paper book created with Rs {config.PAPER_STARTING_CASH:,.0f} virtual cash")

    # ------------------------------------------------------------------ data
    provider = data_providers.get_provider(warnings)
    print(f"Fetching daily history for {len(config.WATCHLIST)} commodities "
          f"(provider: {provider.name})...")
    histories = provider.fetch_history(list(config.WATCHLIST), warnings)
    if not histories and provider.name != "YF_PROXY":
        print(f"{provider.name} returned no data - falling back to yfinance proxies...")
        provider = data_providers.YFinanceProxyProvider()
        histories = provider.fetch_history(list(config.WATCHLIST), warnings)
    if not histories:
        print("FATAL: no market data available - aborting run.")
        return 1
    data_date = data_providers.latest_bar_date(histories, run_date)

    # Paper booking uses REAL MCX prices only. The yfinance proxy quotes a
    # different price scale than MCX contracts (e.g. ZINC proxy ~265 vs MCX
    # ZINCMINI ~375); booking on proxy data and later marking on Fyers produced
    # phantom P&L. So on proxy runs we still scan/alert on signals but do NOT
    # open, close, or mark the paper book.
    mcx_live = provider.name != "YF_PROXY"
    if not mcx_live:
        warnings.append("Paper book FROZEN this run: only proxy (non-MCX) data "
                        "available — run fyers_login.py so real MCX prices book "
                        "trades. Signals still scanned/alerted, no positions booked.")

    snapshots = {}
    for commodity, df in histories.items():
        try:
            snapshots[commodity] = compute_snapshot(commodity, df,
                                                    config.MACD_CROSS_LOOKBACK)
        except Exception as exc:
            warnings.append(f"{commodity}: indicator computation failed ({exc}) - skipped")

    # ------------------------------------------------------- news + sentiment
    all_commodities = sorted(snapshots)
    if args.skip_news:
        print("Skipping news fetch (--skip-news) - using anchor-cached sentiment...")
        headlines = {c: [] for c in all_commodities}
        global_headlines: list[dict] = []
        use_llm = False
    else:
        print(f"Collecting news for {len(all_commodities)} commodities + global macro...")
        headlines, global_headlines = news.fetch_headlines_bulk(all_commodities, warnings)
        use_llm = not args.no_llm
        if use_llm:
            print(f"Scoring sentiment + tagging events via Claude CLI "
                  f"(cached per anchor {sentiment_key})...")

    macro_hint = db.get_latest_market_context(conn)
    sentiments = sentiment.score_commodities(
        conn, sentiment_key, headlines, global_headlines, warnings, use_llm,
        macro_context=dict(macro_hint) if macro_hint else None)
    llm_sources = {s["source"] for s in sentiments.values()}
    if not sentiments:
        llm_status = "no commodities"
    elif args.skip_news:
        llm_status = "cached (news skipped)"
    elif llm_sources == {"neutral_fallback"} and use_llm:
        llm_status = "FALLBACK (neutral)"
    elif "claude_cli" in llm_sources:
        llm_status = f"Claude CLI ({config.SENTIMENT_MODEL})"
    else:
        llm_status = "neutral (--no-llm)" if not use_llm else "cached"

    # ------------------------------------------------------------- exit logic
    print("Evaluating active picks for exit signals...")
    closed = exits.evaluate_active_picks(conn, snapshots, histories, sentiments,
                                         run_date, warnings)
    # paper exits BEFORE new entries so freed margin/cash is available
    paper_exits = (paper.close_positions_for_exits(conn, closed, run_date,
                                                   run_slot, warnings)
                   if mcx_live else [])

    # ----------------------------------------------------------- strategy fleet
    # Yesterday's post-mortem lessons steer today's LLM proposals + web discovery
    # (empty string when the post-mortem hasn't run — prompts stay unchanged);
    # the structured field bias steers the genetic mixer's gene library.
    lessons_row = db.get_latest_trade_lessons(conn)
    lessons_text = postmortem.format_for_prompt(lessons_row)
    seek_fields, avoid_fields = postmortem.field_bias(lessons_row)
    print("Evaluating strategy fleet...")
    strategy_ledger = strategy_engine.evaluate_and_evolve(
        conn, run_date, run_slot, sentiments, warnings, use_llm=use_llm,
        lessons_text=lessons_text)
    for event in strategy_ledger["events"]:
        if event["type"] == "retired":
            print(f"  Retired {event['variant_key']}: {event['reason']}")
        elif event["type"] == "created":
            print(f"  Created {event['variant_key']} (replacing {event['parent']})")
        elif event["type"] == "wildcard_created":
            print(f"  Wildcard variant {event['variant_key']} added")
        elif event["type"] == "graduate_candidate":
            print(f"  {event['variant_key']} flagged as a graduate candidate")

    # ------------------------------------------- strategy discovery + mixing
    # Once/day on the pinned anchor slot (DISCOVERY_RUN_SLOT, default 09:00):
    # search the web for swing strategies + breed the EXPR gene pool, gate on
    # out-of-sample history, register winners. Pipeline also self-guards to
    # once/day so a re-run on the same slot won't double-register.
    if (config.DISCOVERY_ENABLED and not args.skip_news
            and run_slot == config.DISCOVERY_RUN_SLOT):
        print("Running strategy discovery + genetic mixer (once/day)...")
        disc = discovery_pipeline.run_pipeline(
            conn, histories, run_date, warnings, use_llm=use_llm,
            lessons_text=lessons_text, seek_fields=seek_fields,
            avoid_fields=avoid_fields)
        if disc.get("skipped"):
            print(f"  discovery: skipped ({disc['skipped']})")
        else:
            print(f"  discovery: {len(disc['registered'])} registered, "
                  f"{disc['rejected']} rejected by gate, {len(disc['flagged'])} "
                  f"flagged (need indicators we don't compute)")
        # refresh the ledger so freshly-registered EXPR variants scan this run
        strategy_ledger["active_by_channel"]["EXPR"] = db.get_active_strategies(
            conn, channel="EXPR")

    # ------------------------------------------------------------- new picks
    anchor_date, anchor_slot = market_calendar.current_anchor_slot(now)
    slot_events = db.get_events_for_slot(conn, anchor_date, anchor_slot)
    context = signals.build_toggle_context(
        macro_context=strategy_ledger["market_context"], events=slot_events)

    print("Scanning for news-catalyst picks (NEWS, both directions)...")
    new_picks = signals.scan_news_picks(conn, snapshots, sentiments, run_date,
                                        top_n=args.top)
    for channel in config.EVOLVING_CHANNELS:
        n_variants = len(strategy_ledger["active_by_channel"][channel])
        print(f"Scanning {channel} ({n_variants} active variant(s), both directions)...")
        new_picks += signals.scan_channel_picks(conn, channel, snapshots, sentiments,
                                                run_date, context, top_n=args.top)
    expr_variants = strategy_ledger["active_by_channel"].get("EXPR", [])
    if expr_variants:
        print(f"Scanning EXPR ({len(expr_variants)} discovered variant(s), both directions)...")
        new_picks += signals.scan_channel_picks(conn, "EXPR", snapshots, sentiments,
                                                run_date, context, top_n=args.top)

    paper_entries = (paper.open_positions_for_picks(
        conn, new_picks, snapshots, run_date, run_slot, warnings,
        capital_weights=strategy_ledger["capital_weights"])
        if mcx_live else [])

    # -------------------------------------------------------- active overview
    active_rows = []
    for p in db.get_active_picks(conn):
        snap = snapshots.get(p["commodity"])
        row = dict(p)
        if snap:
            sign = 1 if p["direction"] == "LONG" else -1
            row["ltp"] = round(snap.close, 2)
            row["pct_to_target"] = round(
                sign * (p["target_price"] - snap.close) / snap.close * 100, 2)
            row["pct_to_stop"] = round(
                sign * (p["stop_price"] - snap.close) / snap.close * 100, 2)
        row["sentiment"] = (sentiments.get(p["commodity"]) or {}).get("score")
        active_rows.append(row)

    stats = db.get_closed_picks_stats(conn)
    # On proxy runs, show the book but mark at entry (no P&L) and don't write the
    # equity curve — proxy prices must never value MCX positions.
    paper_book = (paper.mark_to_market(conn, snapshots, run_date, run_slot)
                  if mcx_live
                  else paper.mark_to_market(conn, {}, run_date, run_slot, write=False))

    # ------------------------------------------------- tracking history log
    for p in active_rows:
        sent_info = sentiments.get(p["commodity"]) or {}
        sign = 1 if p["direction"] == "LONG" else -1
        ret = (round(sign * (p["ltp"] - p["entry_price"]) / p["entry_price"] * 100, 2)
               if p.get("ltp") else None)
        db.upsert_tracking(
            conn, run_date, run_slot, "PICK", p["commodity"],
            p.get("channel", "TECHNICAL"), p["direction"], p.get("ltp"), ret,
            sent_info.get("score"), sent_info.get("summary"),
            f"ACTIVE since {p['entry_date']}; target {p['target_price']}, "
            f"stop {p['stop_price']}",
        )
    for e in closed:
        sent_info = sentiments.get(e["commodity"]) or {}
        db.upsert_tracking(
            conn, run_date, run_slot, "PICK", e["commodity"], e.get("channel"),
            e["direction"], e["exit_price"], e["pnl_pct"], sent_info.get("score"),
            sent_info.get("summary"), f"EXIT {e['status']}: {e['exit_reason']}",
        )
    for pp in paper_book["open_positions"]:
        sent_info = sentiments.get(pp["commodity"]) or {}
        db.upsert_tracking(
            conn, run_date, run_slot, "PAPER", pp["commodity"], pp["strategy"],
            pp["direction"], pp["ltp"], None, sent_info.get("score"),
            sent_info.get("summary"),
            f"{pp['lots']} lot(s) {pp['trade_symbol']} @ "
            f"{pp['entry_fill_price']:.2f} since {pp['entry_date']}; "
            f"unrl Rs {pp['unrealized_pnl']:+,.0f}",
        )

    # --------------------------------------------------------------- discord
    has_activity = discord_alerts.has_reportable_activity(
        closed, new_picks, paper_entries, paper_exits, strategy_ledger["events"])
    is_anchor = market_calendar.is_anchor_run(now)
    if args.no_discord:
        discord_status = "skipped (--no-discord)"
    elif args.skip_news and not has_activity:
        discord_status = "skipped (quiet - no activity)"
    else:
        print("Sending Discord alerts...")
        discord_status = discord_alerts.send_report(
            run_date, closed, new_picks, active_rows, stats, warnings,
            paper_entries=paper_entries, paper_exits=paper_exits,
            paper_book=paper_book, strategy_ledger=strategy_ledger,
            commodity_events=slot_events, include_macro=is_anchor)

    # If the book froze (no fresh Fyers login), nudge Discord — throttled hourly
    # so the 30-min scans don't spam the channel.
    if not mcx_live and not args.no_discord:
        print(f"Fyers login reminder: {discord_alerts.send_login_reminder(warnings)}")

    # Health alert for news/LLM failures on scheduled (anchor) runs — the
    # half-hourly --skip-news scans do no news/LLM work so they can't trip it.
    if not args.skip_news and not args.no_discord:
        fail_status = discord_alerts.send_failure_alerts(run_date, run_slot, warnings)
        if fail_status != "no failures" and not fail_status.startswith("throttled"):
            print(f"Health alert: {fail_status}")

    # -------------------------------------------------------------- dashboard
    dashboard.render(
        run_date=run_date, run_slot=run_slot, data_date=data_date,
        provider=provider.name, commodities_scanned=len(histories),
        llm_status=llm_status, exits=closed, active_picks=active_rows,
        new_picks=new_picks, stats=stats, warnings=warnings,
        discord_status=discord_status, paper_entries=paper_entries,
        paper_exits=paper_exits, paper_book=paper_book,
        market_context=strategy_ledger["market_context"],
    )

    db.log_run(conn, run_date, run_slot, started_at,
               datetime.now().isoformat(timespec="seconds"), provider.name,
               len(histories), len(new_picks), len(closed), warnings)

    # ---------------------------------------------------------- web dashboard
    try:
        html_path = web_dashboard.write(conn)
        print(f"Web dashboard updated: {html_path.resolve().as_uri()}")
    except Exception as exc:
        print(f"Web dashboard render failed ({exc}) - run unaffected")

    # --------------------------------------------------- reflective post-mortem
    # Once/day on the evening anchor, after the day's trades have settled:
    # diagnose recent closed trades and store lessons that steer tomorrow's
    # 09:00 discovery + LLM proposals. Runs last so it never delays alerts.
    if (config.POSTMORTEM_ENABLED and not args.skip_news
            and run_slot == config.POSTMORTEM_RUN_SLOT):
        print("Running trade post-mortem (once/day)...")
        pm = postmortem.diagnose(conn, run_date, warnings, use_llm=use_llm)
        if pm.get("skipped"):
            print(f"  post-mortem: skipped ({pm['skipped']})")
        else:
            print(f"  post-mortem: {pm['trades_analyzed']} trades "
                  f"({pm['losers']} losers) -> {len(pm['avoid'])} avoid / "
                  f"{len(pm['seek'])} seek lessons")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
