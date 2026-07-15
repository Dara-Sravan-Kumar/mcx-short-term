"""Phase 3 — web strategy discoverer (two lanes: TOP/proven + LATEST/emerging).

Runs once/day on the existing schedule. For each lane it asks the Claude CLI
(same subscription plumbing as sentiment, with web search enabled) to find
published DAILY-BAR SWING commodity/MCX strategies and TRANSLATE each entry rule
into a boolean expression over ONLY the indicator vocabulary the bot already
computes. Two outcomes per strategy:
  (a) fully expressible  -> a candidate spec (caller gates + registers), or
  (b) needs an indicator we don't compute (COT, term structure, seasonality, ...)
      -> a flagged "needs indicator X" report for HUMAN review, never auto-run.

The horizon filter (daily swing only; reject intraday & long-term) is baked into
BOTH the search prompt AND the expressibility check. The live web call degrades
gracefully to [] if the CLI/web is unavailable — discovery is best-effort.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import config
from mcxbot import strategy_expr

# Two query lanes. Both carry the horizon + commodity + MCX filter in the prompt.
QUERY_LANES = {
    "top": "established, widely-documented, battle-tested",
    "latest": "newly published in roughly the last 12 months (recent blogs, "
              "papers, trading journals, forums)",
}


def _vocabulary() -> str:
    return ", ".join(strategy_expr.INDICATOR_FIELDS)


def _build_prompt(lane_descriptor: str, lessons_text: str = "") -> str:
    lo, hi = config.DISCOVERY_HORIZON_MIN_DAYS, config.DISCOVERY_HORIZON_MAX_DAYS
    steer = ""
    if lessons_text:
        steer = (f"\n{lessons_text}\nUse these lessons to prioritise setups that "
                 "address what has been failing and reinforce what has worked — "
                 "but still only return strategies that pass the filters below.\n")
    return f"""You are a quant researcher for an MCX commodity-futures SWING trading bot
(DAILY bars only; positions held ~{lo}-{hi} trading days; exits are technical).
{steer}
Search the web for {lane_descriptor} SWING trading strategies for commodities /
MCX futures (gold, silver, crude oil, natural gas, copper, aluminium, zinc,
lead, nickel).

STRICT horizon filter — include ONLY daily-bar swing/positional strategies whose
exits are technical over days. REJECT intraday/scalping (no intraday data exists)
and REJECT long-term/fundamental/buy-and-hold.

Translate each strategy's ENTRY rule into a boolean expression that references
ONLY these indicator fields (NO others exist):
{_vocabulary()}
Allowed operators: `and or not`, comparisons (< <= > >= == !=), `+ - * /`, and
calls to abs/min/max. Inline numeric thresholds as literals. Pick a direction
(LONG or SHORT); if a strategy works both ways, emit two items.

If a strategy REQUIRES an indicator NOT in the list above (e.g. COT positioning,
term structure/contango, seasonality, open interest, USD/DXY correlation,
inventory), DO NOT invent a field — leave entry_expr empty and put the missing
indicator's name in needs_indicator.

Return ONLY a JSON array (3-6 items), each:
{{"name": "...", "source_url": "...", "direction": "LONG" or "SHORT",
  "entry_expr": "<expression, or empty if needs_indicator>",
  "needs_indicator": "<missing indicator name, or empty>",
  "rationale": "<one line>"}}"""


def _extract_json_array(text: str):
    text = (text or "").strip()
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start: end + 1])
        return data if isinstance(data, list) else None
    except json.JSONDecodeError:
        return None


def _call_claude(prompt: str, warnings: list, use_tools: bool = True):
    """`claude -p` with web search; returns a parsed list or None. Best-effort."""
    exe = shutil.which("claude")
    if not exe:
        warnings.append("discovery: Claude CLI not on PATH - skipped")
        return None
    args = [exe, "-p", "--output-format", "json", "--model", config.DISCOVERY_LLM_MODEL]
    if use_tools:
        args += ["--allowedTools", "WebSearch"]
    try:
        proc = subprocess.run(args, input=prompt, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=config.CLAUDE_CLI_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as exc:
        warnings.append(f"discovery: CLI failed ({exc})")
        return None
    if proc.returncode != 0:
        # a bad --allowedTools flag or web-search-off: retry once without tools.
        # Surface it — a silent fall-through means "discovery" is really the
        # model's stale memory, not a live web search (observability the fleet
        # otherwise lacks).
        if use_tools:
            warnings.append("discovery: WebSearch call failed - retrying WITHOUT web "
                            "(candidates come from model knowledge, may be stale)")
            return _call_claude(prompt, warnings, use_tools=False)
        warnings.append(f"discovery: CLI exited {proc.returncode}")
        return None
    text = proc.stdout
    try:
        envelope = json.loads(proc.stdout)
        if isinstance(envelope, dict) and "result" in envelope:
            text = envelope["result"]
    except json.JSONDecodeError:
        pass
    return _extract_json_array(text)


def _classify(item: dict, lane: str, candidates: list, flagged: list) -> None:
    if not isinstance(item, dict):
        return
    name = str(item.get("name", "?"))[:80]
    needs = (item.get("needs_indicator") or "").strip()
    expr = (item.get("entry_expr") or "").strip()
    direction = item.get("direction") if item.get("direction") in strategy_expr.DIRECTIONS else "LONG"

    if needs:
        flagged.append({"name": name, "needs_indicator": needs, "lane": lane,
                        "source_url": item.get("source_url", ""),
                        "rationale": item.get("rationale", "")})
        return
    ok, reason = strategy_expr.is_expressible(expr)
    if not ok:
        flagged.append({"name": name, "needs_indicator": f"unexpressible ({reason})",
                        "lane": lane, "source_url": item.get("source_url", ""),
                        "rationale": item.get("rationale", "")})
        return
    candidates.append({
        "entry_expr": expr, "direction": direction,
        "min_reward_risk": config.MIN_REWARD_RISK,
        "source": f"web:{lane}", "name": name,
        "source_url": item.get("source_url", ""),
        "rationale": (item.get("rationale") or "")[:200],
    })


def discover(warnings: list | None = None, lessons_text: str = "",
             _caller=None) -> tuple[list[dict], list[dict]]:
    """Run both lanes. Returns (candidate_specs, flagged_reports).

    lessons_text (from the post-mortem) is prepended to each lane's prompt to
    steer the search toward what this book has learned. Pure of DB and the
    backtest gate — the caller gates candidates and registers up to the daily
    throttle. _caller injects the LLM function for testing."""
    warnings = warnings if warnings is not None else []
    if not config.DISCOVERY_ENABLED:
        return [], []
    call = _caller or _call_claude
    candidates: list[dict] = []
    flagged: list[dict] = []
    for lane, descriptor in QUERY_LANES.items():
        raw = call(_build_prompt(descriptor, lessons_text), warnings) or []
        for item in raw:
            _classify(item, lane, candidates, flagged)
    return candidates, flagged
