"""Discord delivery via bot token + channel IDs (plain REST, no gateway).

Picks, paper book, strategy ledger, and macro/event digest are sent as
SEPARATE messages (optionally separate channels — DISCORD_MCX_* in .env).
Degrades to a warning if unconfigured or on HTTP errors.
"""
from __future__ import annotations

import time

import requests

import config

RED = 0xE74C3C
GREEN = 0x2ECC71
BLUE = 0x3498DB
PURPLE = 0x9B59B6
GREY = 0x95A5A6
GOLD = 0xF1C40F
ORANGE = 0xE67E22

_COMMODITY_ICON = {
    "GOLD": ":coin:", "SILVER": ":white_circle:", "CRUDEOIL": ":oil_drum:",
    "NATURALGAS": ":fire:", "COPPER": ":tools:", "ALUMINIUM": ":nut_and_bolt:",
    "ZINC": ":chains:", "LEAD": ":battery:", "NICKEL": ":gear:",
}

_DIRECTION_BADGE = {"LONG": ":arrow_up: LONG", "SHORT": ":arrow_down: SHORT"}


def _icon(commodity: str) -> str:
    return _COMMODITY_ICON.get(commodity, ":package:")


def _badge(direction: str) -> str:
    return _DIRECTION_BADGE.get(direction, direction)


def _post(token: str, channel_id: str, payload: dict, warnings: list[str]) -> bool:
    url = f"{config.DISCORD_API_BASE}/channels/{channel_id}/messages"
    headers = {"Authorization": f"Bot {token}"}
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code == 429:  # rate limited — retry once
            retry_after = float(resp.json().get("retry_after", 1.0))
            time.sleep(min(retry_after, 10.0))
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
        if resp.status_code >= 400:
            warnings.append(f"Discord post failed ({resp.status_code}): {resp.text[:150]}")
            return False
        return True
    except requests.RequestException as exc:
        warnings.append(f"Discord post failed: {exc}")
        return False


def _login_reminder_state():
    """Path to the login-reminder throttle state file.

    ┌─ SHARED CROSS-REPO CONTRACT — read before editing ─────────────────────┐
    │ mcxbot and stockbot (stocks-short-term) share ONE Fyers token via       │
    │ FYERS_TOKEN_PATH, so they must ALSO share ONE 60-min login-reminder      │
    │ throttle — otherwise both fire their own nudge and you get two           │
    │ near-simultaneous pings for a single stale token. That coordination is   │
    │ this exact path: <FYERS_TOKEN_PATH dir>/.fyers_login_reminder_sent.      │
    │ stockbot's stockbot/discord_alerts._login_reminder_state() MUST resolve  │
    │ to the identical file. If you change the anchor or the filename here,    │
    │ change it there too, or the shared throttle silently splits into two.    │
    │ (stocks-intraday deliberately does NOT join this — it has its own token/ │
    │  login and its own throttle in bot/alerts.py.)                           │
    └─────────────────────────────────────────────────────────────────────────┘
    Falls back to this bot's data dir when FYERS_TOKEN_PATH is unset."""
    from mcxbot.data_providers.fyers import token_cache_path
    return token_cache_path().parent / ".fyers_login_reminder_sent"


def send_login_reminder(warnings: list[str], throttle_minutes: int = 60) -> str:
    """Hourly-throttled "Fyers login missing" nudge to the paper channel, sent
    when a run finds the paper book FROZEN (stale / no Fyers token). Throttled to
    one post per `throttle_minutes` via a state file next to the SHARED Fyers
    token, so the throttle spans every bot on that one login (and the 30-min
    scans don't spam). Returns a short status string
    (sent / throttled / unconfigured / failed)."""
    from datetime import datetime, timedelta
    now = datetime.now()
    state = _login_reminder_state()
    try:
        if state.exists():
            last = datetime.fromisoformat(
                state.read_text(encoding="utf-8").strip())
            if now - last < timedelta(minutes=throttle_minutes):
                return f"throttled (last {last:%H:%M})"
    except (ValueError, OSError):
        pass
    creds = config.discord_settings()
    token = creds["token"]
    channel = creds["paper_channel"] or creds["picks_channel"]
    if not token or not channel:
        return "unconfigured"
    payload = {"embeds": [{
        "title": ":warning: Fyers login missing — paper book FROZEN",
        "description": (
            "Today's Fyers token is stale, so this run booked **no** trades and "
            "marked nothing.\n\n**Action:** run the daily Fyers login (double-click "
            "**MCXBot Fyers Login**). One login covers all 3 bots. Deadline: "
            "**before 08:45** (earliest fleet run)."),
        "color": ORANGE,
    }]}
    if not _post(token, channel, payload, warnings):
        return "failed"
    try:
        state.write_text(now.isoformat(timespec="seconds"), encoding="utf-8")
    except OSError:
        pass
    return "sent"


# Failure signatures grouped by category, matched (case-insensitive substring)
# against a run's accumulated warnings. These mirror the exact strings the
# news/sentiment/discovery/post-mortem/strategy modules append on degradation,
# so a run that silently fell back to neutral/no-data is surfaced on Discord.
_FAILURE_SIGNATURES = {
    "News fetch": ["news fetch failed"],
    "LLM": [
        "claude cli",                      # sentiment + strategy-proposal CLI errors
        "neutral sentiment used",
        "sentiment missing from llm",
        "discovery:",                      # discovery CLI / WebSearch failures
        "post-mortem:",                    # post-mortem CLI failures
        "strategy proposal llm call failed",
    ],
}

_FAILURE_ALERT_STATE = config.DATA_DIR / ".failure_alert_sent"


def detect_failures(warnings: list[str]) -> dict[str, list[str]]:
    """Bucket a run's warnings into failure categories (News fetch / LLM).
    A warning matches at most one category (first hit wins)."""
    found: dict[str, list[str]] = {}
    for w in warnings:
        wl = w.lower()
        for category, sigs in _FAILURE_SIGNATURES.items():
            if any(s in wl for s in sigs):
                found.setdefault(category, []).append(w)
                break
    return found


def send_failure_alerts(run_date: str, run_slot: str, warnings: list[str],
                        throttle_minutes: int = 55) -> str:
    """Post a consolidated RED health alert when a run's warnings show a news or
    LLM failure. Called on scheduled (anchor) runs — the half-hourly scans skip
    news/LLM so they can't trip these. Login failures are handled separately by
    the hourly send_login_reminder. Lightly throttled to dedupe rapid re-runs.
    Returns a status string. Scans `warnings` BEFORE any of its own posts append
    to the list, so a Discord outage never recurses into a failure."""
    failures = detect_failures(warnings)
    if not failures:
        return "no failures"

    from datetime import datetime, timedelta
    now = datetime.now()
    try:
        if _FAILURE_ALERT_STATE.exists():
            last = datetime.fromisoformat(
                _FAILURE_ALERT_STATE.read_text(encoding="utf-8").strip())
            if now - last < timedelta(minutes=throttle_minutes):
                return f"throttled (last {last:%H:%M})"
    except (ValueError, OSError):
        pass

    cfg = config.discord_settings()
    token = cfg["token"]
    channel = cfg["alerts_channel"] or cfg["strategy_channel"] or cfg["picks_channel"]
    if not token or not channel:
        return "unconfigured"

    fields = []
    for category, items in failures.items():
        # de-duplicate identical warnings, cap the list so the embed stays small
        uniq = list(dict.fromkeys(items))
        shown = uniq[:6]
        extra = f"\n_(+{len(uniq) - len(shown)} more)_" if len(uniq) > len(shown) else ""
        fields.append({
            "name": f":x: {category} — {len(uniq)} issue(s)",
            "value": _clip("\n".join(f"• {w}" for w in shown) + extra, 1000),
            "inline": False,
        })

    payload = {"embeds": [{
        "title": f":stethoscope: MCXBot health alert — {run_date} {run_slot}",
        "description": ("A scheduled run degraded. News/LLM steps below fell back "
                        "instead of using live data — picks/sentiment this run may "
                        "be weaker. Investigate the daily logs."),
        "color": RED,
        "fields": fields,
    }]}
    if not _post(token, channel, payload, warnings):
        return "failed"
    try:
        _FAILURE_ALERT_STATE.write_text(now.isoformat(timespec="seconds"),
                                        encoding="utf-8")
    except OSError:
        pass
    return "sent"


def _chunk_embeds(embeds: list[dict]) -> list[list[dict]]:
    """Respect Discord limits: <=10 embeds and <=6000 chars per message."""
    chunks, current, size = [], [], 0
    for e in embeds:
        e_size = len(str(e.get("title", ""))) + len(str(e.get("description", "")))
        for f in e.get("fields", []):
            e_size += len(str(f.get("name", ""))) + len(str(f.get("value", "")))
        if current and (len(current) >= 10 or size + e_size > 5500):
            chunks.append(current)
            current, size = [], 0
        current.append(e)
        size += e_size
    if current:
        chunks.append(current)
    return chunks


def _clip(text: str, limit: int = 1000) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def build_picks_embeds(run_date: str, exits: list[dict], new_picks: list[dict],
                       active_picks: list[dict]) -> list[dict]:
    embeds: list[dict] = []

    # Exit signals (red)
    if exits:
        lines = []
        for e in exits:
            lines.append(
                f"**{e['commodity']}** {_badge(e['direction'])} [{e['status']}]  "
                f"{e['entry_price']:.2f} -> {e['exit_price']:.2f}  "
                f"(**{e['pnl_pct']:+.2f}%**)\n> {e['exit_reason']}"
            )
        embeds.append({
            "title": ":rotating_light: EXIT SIGNALS - Suggested to Close",
            "description": _clip("\n\n".join(lines), 4000),
            "color": RED,
        })
    else:
        embeds.append({
            "title": ":rotating_light: EXIT SIGNALS",
            "description": "No exit signals this run - all tracked picks intact.",
            "color": GREY,
        })

    # New picks (green long / red short accents in the name line)
    if new_picks:
        fields = []
        for p in new_picks:
            fields.append({
                "name": (f"{_icon(p['commodity'])} {p['commodity']} "
                         f"{_badge(p['direction'])}  [{p.get('channel', '?')}]"),
                "value": _clip(
                    f"{p.get('trade_symbol', '')} | Entry: **{p['entry_price']:.2f}**  |  "
                    f"Target: **{p['target_price']:.2f}**  |  "
                    f"Stop: **{p['stop_price']:.2f}**\n"
                    f"R:R {p.get('reward_risk', 0):.1f}  |  RSI {p.get('rsi_at_entry', 0):.0f}  |  "
                    f"Sentiment {p.get('sentiment_at_entry', 0):+.2f}\n"
                    f"_{p.get('rationale', '')}_"
                ),
                "inline": False,
            })
        embeds.append({
            "title": f":sparkles: NEW MCX PICKS - {run_date}",
            "color": GREEN,
            "fields": fields[:25],
        })
    else:
        embeds.append({
            "title": f":sparkles: NEW MCX PICKS - {run_date}",
            "description": "No new setups met all entry criteria this run.",
            "color": GREY,
        })

    # Active picks (blue)
    if active_picks:
        lines = []
        for p in active_picks:
            ltp = p.get("ltp")
            ltp_txt = f"{ltp:.2f}" if isinstance(ltp, (int, float)) else "-"
            tgt = p.get("pct_to_target")
            stp = p.get("pct_to_stop")
            tgt_txt = f"{tgt:+.1f}%" if isinstance(tgt, (int, float)) else "-"
            stp_txt = f"{stp:+.1f}%" if isinstance(stp, (int, float)) else "-"
            lines.append(
                f"**{p['commodity']}** {_badge(p['direction'])}  "
                f"entry {p['entry_price']:.2f} ({p['entry_date']})  "
                f"LTP {ltp_txt}  |  to target: {tgt_txt}  |  to stop: {stp_txt}"
            )
        embeds.append({
            "title": ":eyes: ACTIVE PICKS - Being Tracked",
            "description": _clip("\n".join(lines), 4000),
            "color": BLUE,
        })
    return embeds


def build_paper_embeds(run_date: str, paper_entries: list[dict],
                       paper_exits: list[dict], paper_book: dict) -> list[dict]:
    """Every paper action gets an alert — the user mirrors trades manually."""
    embeds: list[dict] = []

    opens = [a for a in paper_entries if a["action"] == "OPEN"]
    skips = [a for a in paper_entries if a["action"] == "SKIP"]
    if opens:
        fields = []
        for a in opens:
            rr = a.get("reward_risk")
            rr_txt = f"{rr:.1f}" if isinstance(rr, (int, float)) else "-"
            fields.append({
                "name": (f":money_with_wings: OPEN {_badge(a['direction'])} "
                         f"{a['commodity']}  [{a['strategy']}]"),
                "value": _clip(
                    f"**{a['lots']} lot(s) {a['trade_symbol']} ({a['lot_desc']}) @ "
                    f"{a['fill_price']:.2f}**\n"
                    f"Margin blocked: ₹{a['margin_blocked']:,.0f} "
                    f"(+ ₹{a['charges']:.0f} charges)\n"
                    f"Target: **{a['target_price']:.2f}**  |  "
                    f"Stop: **{a['stop_price']:.2f}**  |  R:R {rr_txt}\n"
                    f"Cash left: ₹{a['cash_after']:,.0f}  |  {a.get('note', '')}\n"
                    f"_{a.get('rationale', '')}_"
                ),
                "inline": False,
            })
        embeds.append({
            "title": f":page_facing_up: PAPER OPENS - {run_date} (mirror manually if convinced)",
            "color": GREEN,
            "fields": fields[:25],
        })
    if paper_exits:
        fields = []
        for a in paper_exits:
            pnl = a["realized_pnl"]
            arrow = ":chart_with_upwards_trend:" if pnl >= 0 else ":chart_with_downwards_trend:"
            fields.append({
                "name": (f"{arrow} CLOSE {_badge(a['direction'])} {a['commodity']}  "
                         f"[{a['strategy']}]  [{a['status']}]"),
                "value": _clip(
                    f"**{a['lots']} lot(s) @ {a['fill_price']:.2f}**  |  "
                    f"charges ₹{a['charges']:.0f}\n"
                    f"Realized P&L: **₹{pnl:+,.0f} ({a['realized_pct']:+.2f}% on margin)**  |  "
                    f"held since {a['entry_date']}\n"
                    f"_{a['exit_reason']}_"
                ),
                "inline": False,
            })
        embeds.append({
            "title": f":outbox_tray: PAPER CLOSES - {run_date}",
            "color": GREEN if all(a["realized_pnl"] >= 0 for a in paper_exits) else RED,
            "fields": fields[:25],
        })

    strat = paper_book.get("strategy_stats", {})
    strat_lines = [
        f"{name}: {st['closed']} closed, {st['win_rate']:.0f}% wins, "
        f"₹{st['realized_pnl']:+,.0f}"
        for name, st in strat.items() if st["closed"]
    ]
    desc = (
        f"Equity: **₹{paper_book['equity']:,.0f}** "
        f"({paper_book['total_return_pct']:+.2f}% on ₹{paper_book['starting_cash']:,.0f})\n"
        f"Cash: ₹{paper_book['cash']:,.0f}  |  "
        f"Margin blocked: ₹{paper_book['margin_blocked']:,.0f} "
        f"({paper_book['margin_utilization_pct']:.0f}% utilization, "
        f"{len(paper_book['open_positions'])} open)\n"
        f"Unrealized: ₹{paper_book['unrealized_pnl']:+,.0f}  |  "
        f"Realized (cum): ₹{paper_book['realized_pnl_cum']:+,.0f}"
    )
    if strat_lines:
        desc += "\n" + " | ".join(strat_lines)
    if skips:
        desc += "\n" + "\n".join(
            f":no_entry_sign: {a['commodity']} {a['direction']} "
            f"[{a['strategy']}] {a['note']}" for a in skips)
    embeds.append({
        "title": f":ledger: PAPER BOOK - {run_date}",
        "description": _clip(desc, 4000),
        "color": PURPLE,
    })

    open_positions = paper_book.get("open_positions") or []
    if open_positions:
        fields = []
        for p in open_positions:
            pnl = p["unrealized_pnl"]
            pnl_pct = pnl / p["margin_blocked"] * 100 if p["margin_blocked"] else 0.0
            ltp = p["ltp"]
            sign = 1 if p["direction"] == "LONG" else -1
            to_tgt = sign * (p["target_price"] - ltp) / ltp * 100 if ltp else 0.0
            to_stop = sign * (p["stop_price"] - ltp) / ltp * 100 if ltp else 0.0
            arrow = ":small_red_triangle:" if pnl >= 0 else ":small_red_triangle_down:"
            fields.append({
                "name": (f"{arrow} {p['commodity']} {_badge(p['direction'])}  "
                         f"[{p['strategy']}]"),
                "value": _clip(
                    f"**{p['lots']} lot(s) {p['trade_symbol']} @ "
                    f"{p['entry_fill_price']:.2f}** ({p['entry_date']})  |  "
                    f"Margin: ₹{p['margin_blocked']:,.0f}\n"
                    f"LTP: **{ltp:.2f}**  |  "
                    f"Unrl P&L: **₹{pnl:+,.0f} ({pnl_pct:+.2f}% on margin)**\n"
                    f"Target: **{p['target_price']:.2f}** ({to_tgt:+.1f}%)  |  "
                    f"Stop: **{p['stop_price']:.2f}** ({to_stop:+.1f}%)\n"
                    f"_{p.get('rationale', '')}_"
                ),
                "inline": False,
            })
        total_margin = sum(p["margin_blocked"] for p in open_positions)
        total_pnl = sum(p["unrealized_pnl"] for p in open_positions)
        embeds.append({
            "title": f":bar_chart: OPEN POSITIONS - Full Ledger ({run_date})",
            "color": BLUE,
            "fields": fields[:25],
            "footer": {"text": (
                f"Margin deployed: ₹{total_margin:,.0f}  |  "
                f"Unrealized P/L: ₹{total_pnl:+,.0f}"
            )},
        })
    return embeds


def build_strategy_ledger_embed(run_date: str, strategy_ledger: dict) -> list[dict]:
    """strategy_ledger is strategy_engine.evaluate_and_evolve()'s return value."""
    active_by_channel = strategy_ledger.get("active_by_channel", {})
    ledger_stats = strategy_ledger.get("ledger_stats", {})
    capital_weights = strategy_ledger.get("capital_weights", {})
    events = strategy_ledger.get("events", [])

    fields = []
    for channel in (*config.EVOLVING_CHANNELS, "NEWS"):
        for variant in active_by_channel.get(channel, []):
            key = variant["variant_key"]
            stats = ledger_stats.get(key, {"closed": 0, "win_rate": 0.0, "realized_pnl": 0.0})
            weight = capital_weights.get(key, 0.0)
            flag = "  :trophy:" if variant["graduate_candidate"] else ""
            fields.append({
                "name": f"{key}{flag}",
                "value": _clip(
                    f"Closed: **{stats['closed']}**  |  Win rate: **{stats['win_rate']:.0f}%**  |  "
                    f"Realized P&L: **₹{stats['realized_pnl']:+,.0f}**\n"
                    f"Capital weight: **{weight:.0f}%**  |  Origin: {variant['origin']}"
                ),
                "inline": False,
            })

    embeds = [{
        "title": f":dna: STRATEGY LEDGER - {run_date}",
        "color": GOLD,
        "fields": fields[:25],
    }]

    if events:
        lines = []
        for e in events:
            if e["type"] == "retired":
                lines.append(f":skull: **{e['variant_key']}** retired — {e['reason']}")
            elif e["type"] == "created":
                lines.append(f":seedling: **{e['variant_key']}** created, replacing "
                             f"**{e['parent']}** — {e['rationale']}")
            elif e["type"] == "wildcard_created":
                lines.append(f":game_die: **{e['variant_key']}** wildcard added — {e['rationale']}")
            elif e["type"] == "graduate_candidate":
                lines.append(f":trophy: **{e['variant_key']}** flagged as a graduate candidate "
                             "— paper-proven; future real-trading allowlist")
        embeds.append({
            "title": ":arrows_counterclockwise: STRATEGY CHANGES TODAY",
            "description": _clip("\n\n".join(lines), 4000),
            "color": GOLD,
        })
    return embeds


def build_macro_embed(run_date: str, market_context: dict,
                      commodity_events: list) -> list[dict]:
    """Macro regime + tagged events digest (anchor runs)."""
    ctx = market_context or {}
    bits = []
    if ctx.get("dxy_close") is not None:
        bits.append(f"DXY: **{ctx['dxy_close']:.2f}** ({ctx.get('dxy_regime', '?')}, "
                    f"{ctx.get('dxy_return_pct') or 0:+.2f}%)")
    if ctx.get("us10y_yield") is not None:
        bits.append(f"US10Y: **{ctx['us10y_yield']:.2f}%**")
    if ctx.get("sp500_return_pct") is not None:
        bits.append(f"S&P500: **{ctx['sp500_return_pct']:+.2f}%**")
    if ctx.get("usdinr") is not None:
        bits.append(f"USDINR: **{ctx['usdinr']:.2f}** "
                    f"({ctx.get('usdinr_return_pct') or 0:+.2f}%)")
    if ctx.get("vix") is not None:
        bits.append(f"VIX: **{ctx['vix']:.1f}** ({ctx.get('vix_regime', '?')})")
    flags = []
    if ctx.get("risk_off"):
        flags.append(":warning: RISK-OFF")
    if ctx.get("global_crash"):
        flags.append(":rotating_light: GLOBAL CRASH DAY")

    desc = "  |  ".join(bits) if bits else "Macro data unavailable this run."
    if flags:
        desc += "\n" + "  ".join(flags)

    event_lines = []
    for e in commodity_events or []:
        badge = {"BULLISH": ":arrow_up:", "BEARISH": ":arrow_down:"}.get(
            e["direction_hint"], ":left_right_arrow:")
        event_lines.append(f"{badge} **{e['commodity']}** [{e['event_type']}] {e['note']}")
    if event_lines:
        desc += "\n\n**Tagged events this slot:**\n" + _clip("\n".join(event_lines), 2500)

    return [{
        "title": f":globe_with_meridians: MACRO & EVENTS - {run_date}",
        "description": _clip(desc, 4000),
        "color": ORANGE,
    }]


def has_reportable_activity(closed: list[dict], new_picks: list[dict],
                            paper_entries: list[dict] | None,
                            paper_exits: list[dict] | None,
                            strategy_events: list[dict] | None) -> bool:
    """True if this run produced anything worth alerting on. Keeps the 30-min
    in-between runs quiet on Discord when nothing happened; anchor runs always
    report regardless."""
    paper_opens = [a for a in (paper_entries or []) if a.get("action") == "OPEN"]
    return bool(closed or new_picks or paper_opens or paper_exits or strategy_events)


def send_report(run_date: str, exits: list[dict], new_picks: list[dict],
                active_picks: list[dict], stats: dict, warnings: list[str],
                paper_entries: list[dict] | None = None,
                paper_exits: list[dict] | None = None,
                paper_book: dict | None = None,
                strategy_ledger: dict | None = None,
                commodity_events: list | None = None,
                include_macro: bool = False) -> str:
    """Send picks (+ paper book + strategy ledger + macro digest) messages.
    Returns status text."""
    cfg = config.discord_settings()
    if not cfg["token"] or not cfg["picks_channel"]:
        warnings.append("Discord not configured (set DISCORD_MCX_BOT_TOKEN and "
                        "DISCORD_MCX_PICKS_CHANNEL_ID in .env)")
        return "not configured"

    picks_channel = cfg["picks_channel"]
    paper_channel = cfg["paper_channel"] or picks_channel
    strategy_channel = cfg["strategy_channel"] or picks_channel
    macro_channel = cfg["macro_channel"] or picks_channel

    ok = True
    for chunk in _chunk_embeds(build_picks_embeds(run_date, exits, new_picks, active_picks)):
        ok &= _post(cfg["token"], picks_channel, {"embeds": chunk}, warnings)
        time.sleep(0.5)
    if paper_book is not None:
        for chunk in _chunk_embeds(build_paper_embeds(
                run_date, paper_entries or [], paper_exits or [], paper_book)):
            ok &= _post(cfg["token"], paper_channel, {"embeds": chunk}, warnings)
            time.sleep(0.5)
    if strategy_ledger is not None:
        for chunk in _chunk_embeds(build_strategy_ledger_embed(run_date, strategy_ledger)):
            ok &= _post(cfg["token"], strategy_channel, {"embeds": chunk}, warnings)
            time.sleep(0.5)
        if include_macro:
            for chunk in _chunk_embeds(build_macro_embed(
                    run_date, strategy_ledger.get("market_context", {}),
                    commodity_events or [])):
                ok &= _post(cfg["token"], macro_channel, {"embeds": chunk}, warnings)
                time.sleep(0.5)
    return "sent" if ok else "partial failure"
