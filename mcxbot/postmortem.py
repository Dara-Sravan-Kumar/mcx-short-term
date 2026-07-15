"""Reflective post-mortem — diagnose the day's closed trades, distill lessons.

The generation/selection core (propose -> backtest-gate -> paper-trade ->
retire/reweight) learns only by slow selection pressure: losers are killed after
enough trades. This module adds the reflective front-end the fleet was missing.

Once/day on POSTMORTEM_RUN_SLOT (evening, after trades settle) it feeds the most
recent CLOSED picks — status, the exit-engine's plain-language exit_reason, P&L,
the technicals + sentiment recorded at entry, and the macro regime — plus
per-variant realized P&L to `claude -p` (subscription-billed, no API key). The
model returns a diagnosis: failure_patterns, plus forward guidance as `avoid`
and `seek` lists. Lessons are persisted to trade_lessons and read back the next
morning by discovery.discover() and strategy_engine's proposal prompt, so
generation is steered by what the book actually learned.

Best-effort and non-blocking: a missing CLI, an unparseable reply, or too few
closed trades yields no lessons and the trading run is unaffected. Pure of the
scan/paper path — it only reads closed history and writes trade_lessons.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import config
from mcxbot import db, strategy_expr

# The indicator fields a lesson may name in avoid_fields / seek_fields. This is
# the exact vocabulary the genetic mixer's genes are built from, so field-level
# guidance maps directly onto gene selection (no fuzzy text matching).
_VOCAB = sorted(strategy_expr.INDICATOR_FIELDS)

INSTRUCTIONS = """You are a trading coach reviewing an MCX (India) commodity-futures \
SWING bot's recently CLOSED paper trades (daily bars, ~2-10 day holds, both LONG and \
SHORT). Diagnose WHY trades failed and give forward guidance the bot can act on when \
it (a) searches the web for new strategies and (b) proposes/breeds new variants.

Look for PATTERNS across trades, not one-offs: a channel/direction that keeps losing, \
a market regime (high VIX, strong dollar, risk-off) where setups break, entries that \
are consistently too early/late, stops too tight (large MFE then stopped), targets too \
far (large MFE never captured), exits (SETUP_BROKEN) firing on noise.

Return ONLY a JSON object, no prose, no markdown fences, exactly this shape:
{"summary": "<=3 sentence plain-language diagnosis of the day's trading",
 "failure_patterns": [{"pattern": "<one line>", "evidence": "<trades/stats that show it>"}],
 "avoid": ["<specific setup/condition/regime to steer AWAY from>", ...],
 "seek": ["<specific setup/condition to steer TOWARD>", ...],
 "avoid_fields": ["<indicator field over-represented in losers>", ...],
 "seek_fields": ["<indicator field the winners share>", ...]}
Keep avoid/seek concrete and short (each an actionable phrase), 2-5 items each.
avoid_fields/seek_fields MUST be chosen ONLY from this exact list (or be empty):
""" + ", ".join(_VOCAB)


def _extract_json_object(text: str) -> dict | None:
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start: end + 1])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _pnl_pct(pick) -> float:
    sign = 1 if pick["direction"] == "LONG" else -1
    return sign * (pick["exit_price"] - pick["entry_price"]) / pick["entry_price"] * 100


def _build_prompt(closed_picks: list, ledger_stats: dict, macro) -> str:
    lines = [INSTRUCTIONS, "", "CLOSED TRADES (most recent first):"]
    for p in closed_picks:
        rsi = p["rsi_at_entry"]
        sent = p["sentiment_at_entry"]
        ctx = []
        if rsi is not None:
            ctx.append(f"RSI@entry {rsi:.0f}")
        if sent is not None:
            ctx.append(f"sent@entry {sent:+.2f}")
        # MAE/MFE as % from entry: how far it went against / in favour before exit
        sign = 1 if p["direction"] == "LONG" else -1
        entry = p["entry_price"]
        if p["mae_price"] is not None and entry:
            ctx.append(f"MAE {sign * (p['mae_price'] - entry) / entry * 100:+.1f}%")
        if p["mfe_price"] is not None and entry:
            ctx.append(f"MFE {sign * (p['mfe_price'] - entry) / entry * 100:+.1f}%")
        ctx_str = (", " + ", ".join(ctx)) if ctx else ""
        # exit_reason carries the qualitative "what happened" text from exits.py
        lines.append(
            f"- {p['commodity']} {p['direction']} [{p['channel']}] {p['status']}: "
            f"pnl {_pnl_pct(p):+.1f}%, entry {p['entry_date']}->exit {p['exit_date']}"
            f"{ctx_str}, reason: {p['exit_reason']}")

    lines.append("")
    lines.append("PER-VARIANT REALIZED P&L (paper book):")
    if ledger_stats:
        for key, s in sorted(ledger_stats.items(),
                             key=lambda kv: kv[1].get("realized_pnl", 0.0)):
            if s.get("closed", 0) == 0:
                continue
            pf = s.get("profit_factor")
            pf_str = f"{pf:.2f}" if pf is not None else "n/a"
            lines.append(
                f"- {key}: {s['closed']} closed, win rate {s['win_rate']:.0f}%, "
                f"realized pnl {s['realized_pnl']:.0f}, profit factor {pf_str}")
    else:
        lines.append("- (no closed paper positions yet)")

    if macro is not None:
        lines.append("")
        lines.append(
            f"MARKET REGIME NOW: dollar {macro['dxy_regime']}, VIX {macro['vix_regime']}, "
            f"risk_off {bool(macro['risk_off'])}, USDINR {macro['usdinr']}")
    return "\n".join(lines)


def _call_claude(prompt: str, warnings: list) -> dict | None:
    """One `claude -p` invocation (subscription-billed). Returns dict or None."""
    exe = shutil.which("claude")
    if not exe:
        warnings.append("post-mortem: Claude CLI not on PATH - skipped")
        return None
    try:
        proc = subprocess.run(
            [exe, "-p", "--output-format", "json", "--model", config.POSTMORTEM_LLM_MODEL],
            input=prompt, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=config.CLAUDE_CLI_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        warnings.append(f"post-mortem: CLI failed ({exc})")
        return None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        warnings.append(f"post-mortem: CLI exited {proc.returncode} "
                        f"({detail[0][:120] if detail else ''})")
        return None
    text = proc.stdout
    try:
        envelope = json.loads(proc.stdout)
        if isinstance(envelope, dict) and "result" in envelope:
            text = envelope["result"]
    except json.JSONDecodeError:
        pass
    return _extract_json_object(text)


def _sanitize(parsed: dict) -> dict:
    """Coerce the LLM reply into the stored shape; tolerate missing keys."""
    def _str_list(v):
        if isinstance(v, list):
            return [str(x)[:200] for x in v if str(x).strip()][:5]
        return []

    def _field_list(v):
        # keep only real vocabulary fields, deduped, capped
        if not isinstance(v, list):
            return []
        seen = []
        for x in v:
            f = str(x).strip()
            if f in strategy_expr.INDICATOR_FIELDS and f not in seen:
                seen.append(f)
        return seen[:8]

    patterns = parsed.get("failure_patterns")
    clean_patterns = []
    if isinstance(patterns, list):
        for item in patterns[:6]:
            if isinstance(item, dict):
                clean_patterns.append({
                    "pattern": str(item.get("pattern", ""))[:200],
                    "evidence": str(item.get("evidence", ""))[:200]})
    return {
        "summary": str(parsed.get("summary", ""))[:600],
        "failure_patterns": clean_patterns,
        "avoid": _str_list(parsed.get("avoid")),
        "seek": _str_list(parsed.get("seek")),
        "avoid_fields": _field_list(parsed.get("avoid_fields")),
        "seek_fields": _field_list(parsed.get("seek_fields")),
    }


def diagnose(conn, date: str, warnings: list, use_llm: bool = True) -> dict:
    """Once/day: analyze recent closed trades, persist + return the lessons.

    Returns a summary dict; result['skipped'] is set (and no row written) when
    the pass is a no-op (disabled, already ran, too few trades, no LLM/reply).
    """
    result: dict = {"skipped": None, "trades_analyzed": 0,
                    "summary": "", "avoid": [], "seek": []}
    if not config.POSTMORTEM_ENABLED:
        result["skipped"] = "post-mortem disabled"
        return result
    if not use_llm:
        result["skipped"] = "no LLM this run"
        return result
    if db.count_trade_lessons_today(conn, date) > 0:
        result["skipped"] = "already ran today"
        return result

    closed = db.get_recent_closed_picks(conn, limit=config.POSTMORTEM_LOOKBACK)
    if len(closed) < config.POSTMORTEM_MIN_CLOSED:
        result["skipped"] = f"only {len(closed)} closed trades (<{config.POSTMORTEM_MIN_CLOSED})"
        return result

    ledger_stats = db.get_strategy_ledger_stats(conn)
    macro = db.get_latest_market_context(conn)
    parsed = _call_claude(_build_prompt(closed, ledger_stats, macro), warnings)
    if parsed is None:
        result["skipped"] = "LLM unavailable or reply unparsable"
        return result

    lessons = _sanitize(parsed)
    losers = sum(1 for p in closed if _pnl_pct(p) <= 0)
    db.insert_trade_lessons(conn, {
        "date": date,
        "trades_analyzed": len(closed),
        "losers": losers,
        "summary": lessons["summary"],
        "failure_patterns": json.dumps(lessons["failure_patterns"]),
        "avoid": json.dumps(lessons["avoid"]),
        "seek": json.dumps(lessons["seek"]),
        "avoid_fields": json.dumps(lessons["avoid_fields"]),
        "seek_fields": json.dumps(lessons["seek_fields"]),
        "model": config.POSTMORTEM_LLM_MODEL,
    })
    result.update({"trades_analyzed": len(closed), "losers": losers,
                   "summary": lessons["summary"], "avoid": lessons["avoid"],
                   "seek": lessons["seek"], "avoid_fields": lessons["avoid_fields"],
                   "seek_fields": lessons["seek_fields"]})
    return result


def field_bias(lessons_row) -> tuple[set, set]:
    """(seek_fields, avoid_fields) from a stored lessons row, for the mixer.
    Empty sets when there are no lessons or the columns are absent/blank."""
    if lessons_row is None:
        return set(), set()
    keys = lessons_row.keys() if hasattr(lessons_row, "keys") else []

    def _load(col):
        if col not in keys:
            return set()
        try:
            return {f for f in json.loads(lessons_row[col] or "[]")
                    if f in strategy_expr.INDICATOR_FIELDS}
        except (json.JSONDecodeError, TypeError):
            return set()

    return _load("seek_fields"), _load("avoid_fields")


def format_for_prompt(lessons_row) -> str:
    """Render a stored trade_lessons row as a compact block for injection into
    the discovery / proposal prompts. Empty string when there are no lessons, so
    callers' prompts are unchanged when the post-mortem hasn't run."""
    if lessons_row is None:
        return ""
    try:
        avoid = json.loads(lessons_row["avoid"] or "[]")
        seek = json.loads(lessons_row["seek"] or "[]")
    except (json.JSONDecodeError, TypeError):
        avoid, seek = [], []
    summary = lessons_row["summary"] or ""
    if not (summary or avoid or seek):
        return ""
    parts = [f"\nLESSONS FROM THIS BOOK'S OWN RECENT TRADES ({lessons_row['date']}):"]
    if summary:
        parts.append(summary)
    if avoid:
        parts.append("AVOID: " + "; ".join(avoid))
    if seek:
        parts.append("SEEK: " + "; ".join(seek))
    parts.append("Weigh these lessons; do not let them override sound method.")
    return "\n".join(parts)
