"""LLM news sentiment + macro-event tagging via the Claude Code CLI
(`claude -p`). Runs on the user's Claude subscription — no API billing.

One batched call per anchor slot covers all 9 commodities. Each commodity is
scored for direction (-1 bearish .. +1 bullish) AND tagged with the macro
event types driving it (WAR, SANCTIONS, DISASTER, CENTRAL_BANK, OPEC,
INVENTORY, CHINA_DEMAND, CURRENCY, ETF_FLOWS, DUTY_CHANGE, SUPPLY, DEMAND).
Negative scores are actionable short fuel, not just vetoes. Cached per
anchor key ('YYYY-MM-DD:HHMM') in sentiment_log; events land in
commodity_events for the require_event_catalyst toggle and the dashboards.
Degrades to neutral 0.0 if the CLI is unavailable or output can't be parsed.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess

import config
from mcxbot import db

SYSTEM_INSTRUCTIONS = f"""You are an experienced commodities strategist covering
MCX (India) futures. For EACH commodity block below, read its headlines plus the
shared GLOBAL macro/geopolitics headlines and macro snapshot, and assess the likely
SHORT-TERM (1-10 session) impact on that commodity's MCX price. Weigh wars,
sanctions, shipping disruptions, disasters (hurricanes/droughts/mine accidents),
central-bank actions (Fed/RBI rate path, central-bank gold buying), OPEC+ policy,
inventory reports (EIA/LME), China demand, the dollar (DXY) and USDINR — a weaker
rupee LIFTS MCX prices even when the international price is flat.

Respond with ONLY a JSON array — no prose, no markdown fences. One object per
commodity, exactly this shape:
[{{"commodity": "<key exactly as given>", "score": <float -1.0 to 1.0>,
  "confidence": <float 0.0 to 1.0>, "summary": "<max 2 sentences>",
  "events": [{{"type": "<one of {config.EVENT_TYPES}>",
              "direction": "BULLISH"|"BEARISH"|"NEUTRAL",
              "note": "<max 1 sentence>"}}]}}]

Scoring: -1.0 very bearish, 0.0 neutral, +1.0 very bullish. "events" may be
empty; include only genuine, current drivers. If headlines are stale, generic,
or irrelevant, use score 0.0 with low confidence. Include EVERY commodity
listed, even with no headlines.
"""


def _build_prompt(batch: list[tuple[str, list[dict]]], global_headlines: list[dict],
                  macro_context: dict | None) -> str:
    parts = [SYSTEM_INSTRUCTIONS]
    if macro_context:
        snapshot = {k: v for k, v in macro_context.items() if v is not None}
        parts.append(f"\nMacro snapshot: {snapshot}")
    parts.append("\nGLOBAL macro/geopolitics headlines (shared context):")
    if global_headlines:
        for h in global_headlines:
            date = f" ({h['date']})" if h.get("date") else ""
            parts.append(f"- {h['title']} [{h.get('publisher', '?')}]{date}")
    else:
        parts.append("- (none found)")
    parts.append("\nCommodities and recent headlines:")
    for commodity, headlines in batch:
        name = config.COMMODITIES[commodity]["name"]
        parts.append(f'\n<commodity key="{commodity}" name="{name}">')
        if headlines:
            for h in headlines:
                date = f" ({h['date']})" if h.get("date") else ""
                parts.append(f"- {h['title']} [{h.get('publisher', '?')}]{date}")
        else:
            parts.append("- (no recent headlines found)")
        parts.append("</commodity>")
    return "\n".join(parts)


def _extract_json_array(text: str) -> list | None:
    """Parse a JSON array out of model text, tolerating fences/prose."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith("["):
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end <= start:
            return None
        text = text[start : end + 1]
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else None
    except json.JSONDecodeError:
        return None


def _call_claude_cli(prompt: str, warnings: list[str], attempts: int = 2) -> list | None:
    """One `claude -p` invocation with retry. Returns parsed list or None."""
    exe = shutil.which("claude")
    if not exe:
        warnings.append("Claude CLI ('claude') not found on PATH - neutral sentiment used")
        return None

    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            proc = subprocess.run(
                [exe, "-p", "--output-format", "json", "--model", config.SENTIMENT_MODEL],
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=config.CLAUDE_CLI_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            last_error = f"timed out after {config.CLAUDE_CLI_TIMEOUT}s"
            continue
        except OSError as exc:
            warnings.append(f"Claude CLI failed to launch ({exc}) - neutral sentiment used")
            return None

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            last_error = f"exited {proc.returncode}: {detail[0][:120] if detail else ''}"
            continue

        result_text = proc.stdout
        try:
            envelope = json.loads(proc.stdout)
            if isinstance(envelope, dict) and "result" in envelope:
                result_text = envelope["result"]
        except json.JSONDecodeError:
            pass

        parsed = _extract_json_array(result_text)
        if parsed is not None:
            return parsed
        last_error = "output was not parseable JSON"

    warnings.append(f"Claude CLI batch failed after {attempts} attempts ({last_error}) "
                    "- neutral sentiment used")
    return None


def _clamp(v, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _sanitize_events(raw) -> list[dict]:
    events = []
    if not isinstance(raw, list):
        return events
    for e in raw[:5]:
        if not isinstance(e, dict):
            continue
        etype = str(e.get("type", "")).strip().upper()
        if etype not in config.EVENT_TYPES:
            continue
        direction = str(e.get("direction", "")).strip().upper()
        if direction not in ("BULLISH", "BEARISH", "NEUTRAL"):
            direction = "NEUTRAL"
        events.append({
            "type": etype, "direction": direction,
            "note": str(e.get("note", ""))[:200],
        })
    return events


def _split_key(cache_key: str) -> tuple[str, str]:
    """'YYYY-MM-DD:HHMM' -> (date, slot)."""
    date, _, slot = cache_key.partition(":")
    return date, slot or "0000"


def score_commodities(conn: sqlite3.Connection, cache_key: str,
                      headlines_by_commodity: dict[str, list[dict]],
                      global_headlines: list[dict], warnings: list[str],
                      use_llm: bool = True,
                      macro_context: dict | None = None) -> dict[str, dict]:
    """Return {commodity: {score, confidence, summary, events, source}}.

    Uses the anchor-slot cache first; one batched `claude -p` call scores all
    uncached commodities; neutral 0.0 fallback on any failure."""
    results: dict[str, dict] = {}
    to_score: list[str] = []

    for commodity in headlines_by_commodity:
        cached = db.get_sentiment(conn, commodity, cache_key)
        # A neutral fallback (from a --no-llm/--skip-news run or an earlier CLI
        # failure) is a placeholder, not a real score: when the LLM is available
        # this run, re-score instead of serving the placeholder for the whole slot.
        if cached is not None and cached["source"] == "neutral_fallback" and use_llm:
            cached = None
        if cached is not None:
            try:
                events = json.loads(cached["event_tags"]) if cached["event_tags"] else []
            except json.JSONDecodeError:
                events = []
            results[commodity] = {
                "score": cached["score"], "confidence": cached["confidence"],
                "summary": cached["summary"], "events": events,
                "source": cached["source"],
            }
        else:
            to_score.append(commodity)

    if not to_score:
        return results

    date, slot = _split_key(cache_key)
    llm_scores: dict[str, dict] = {}
    if use_llm and shutil.which("claude") is not None:
        prompt = _build_prompt([(c, headlines_by_commodity[c]) for c in to_score],
                               global_headlines, macro_context)
        parsed = _call_claude_cli(prompt, warnings)
        if parsed is not None:
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                c = str(entry.get("commodity", "")).strip().upper()
                if c not in to_score:
                    continue
                events = _sanitize_events(entry.get("events"))
                rec = {
                    "score": _clamp(entry.get("score"), -1.0, 1.0, 0.0),
                    "confidence": _clamp(entry.get("confidence"), 0.0, 1.0, 0.0),
                    "summary": str(entry.get("summary", ""))[:500],
                    "events": events,
                    "source": "claude_cli",
                }
                llm_scores[c] = rec
                # cache immediately - an interrupted run keeps its progress
                db.upsert_sentiment(
                    conn, c, cache_key, rec["score"], rec["confidence"],
                    rec["summary"], json.dumps(events),
                    len(headlines_by_commodity.get(c, [])), rec["source"],
                )
                db.clear_commodity_events(conn, date, slot, c)
                for e in events:
                    db.insert_commodity_event(conn, date, slot, c, e["type"],
                                              e["direction"], rec["confidence"],
                                              e["note"])
    elif use_llm:
        warnings.append("Claude CLI ('claude') not found on PATH - neutral sentiment used")

    for commodity in to_score:
        entry = llm_scores.get(commodity)
        if entry is None:
            entry = {
                "score": 0.0, "confidence": 0.0,
                "summary": "No LLM sentiment available - neutral fallback",
                "events": [], "source": "neutral_fallback",
            }
            db.upsert_sentiment(
                conn, commodity, cache_key, entry["score"], entry["confidence"],
                entry["summary"], "[]",
                len(headlines_by_commodity.get(commodity, [])), entry["source"],
            )
        results[commodity] = entry

    missing = [c for c in to_score if c not in llm_scores]
    if use_llm and missing and len(missing) < len(to_score):
        warnings.append(f"Sentiment missing from LLM response for: {', '.join(missing)}")
    return results
