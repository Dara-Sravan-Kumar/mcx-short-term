"""Entry scan: turn technical snapshots + sentiment + macro events into new
picks. Ported from stockbot/signals.py, made DIRECTIONAL: every channel gate
takes a direction and mirrors its long logic for shorts (RSI mirrors as
100-x from the same variant params, structural levels flip high/low). One
active pick per commodity across both directions.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import config
from mcxbot import db, strategy_engine, strategy_expr
from mcxbot.indicators import Snapshot, derive_target_stop


@dataclass
class Candidate:
    snap: Snapshot
    direction: str
    target: float
    stop: float
    reward_risk: float
    sentiment: float
    score: float
    rationale: str


def _is_long(direction: str) -> bool:
    return direction == "LONG"


# ---------------------------------------------------------------------------
# Composable toggle conditions (direction-aware) a wildcard variant can combine
# ---------------------------------------------------------------------------

def _toggle_volume_surge(s: Snapshot, context: dict, direction: str) -> bool:
    return s.vol_ratio > config.VOL_RATIO_BONUS_THRESHOLD


def _toggle_order_flow_confirms(s: Snapshot, context: dict, direction: str) -> bool:
    return s.cmf > 0 if _is_long(direction) else s.cmf < 0


def _toggle_vwap_side(s: Snapshot, context: dict, direction: str) -> bool:
    if _is_long(direction):
        return s.close > s.anchored_vwap
    return s.close < s.anchored_vwap_high


def _toggle_poc_side(s: Snapshot, context: dict, direction: str) -> bool:
    return s.close >= s.volume_poc if _is_long(direction) else s.close <= s.volume_poc


def _toggle_near_52w_extreme(s: Snapshot, context: dict, direction: str) -> bool:
    tol = config.BREAKOUT52W_TOLERANCE_PCT / 100
    if _is_long(direction):
        return s.close >= s.high_252d * (1 - tol)
    return s.close <= s.low_252d * (1 + tol)


def _toggle_macro_tailwind(s: Snapshot, context: dict, direction: str) -> bool:
    """A rising dollar is the classic headwind for commodity longs (and
    tailwind for shorts). Unknown regime never blocks."""
    dxy_regime = (context.get("macro") or {}).get("dxy_regime")
    if dxy_regime is None:
        return True
    if _is_long(direction):
        return dxy_regime != "UPTREND"
    return dxy_regime != "DOWNTREND"


def _toggle_event_catalyst(s: Snapshot, context: dict, direction: str) -> bool:
    """Requires a same-slot tagged macro event whose direction matches."""
    hints = (context.get("event_hints") or {}).get(s.commodity, set())
    return ("BULLISH" if _is_long(direction) else "BEARISH") in hints


TOGGLE_CONDITIONS = {
    "require_volume_surge": _toggle_volume_surge,
    "require_order_flow_confirms": _toggle_order_flow_confirms,
    "require_vwap_side": _toggle_vwap_side,
    "require_poc_side": _toggle_poc_side,
    "require_near_52w_extreme": _toggle_near_52w_extreme,
    "require_macro_tailwind": _toggle_macro_tailwind,
    "require_event_catalyst": _toggle_event_catalyst,
}


def build_toggle_context(macro_context: dict | None = None,
                         events: list | None = None) -> dict:
    """Shared per-scan context: latest macro regime + this slot's event tags."""
    event_hints: dict[str, set] = {}
    for e in events or []:
        hint = e["direction_hint"] if e["direction_hint"] else None
        if hint:
            event_hints.setdefault(e["commodity"], set()).add(hint)
    return {"macro": macro_context or {}, "event_hints": event_hints}


def _passes_toggles(s: Snapshot, params: dict, context: dict, direction: str) -> bool:
    for name in params.get("_toggles", []):
        fn = TOGGLE_CONDITIONS.get(name)
        if fn is not None and not fn(s, context, direction):
            return False
    return True


def _mirror_rsi(lo: float, hi: float, direction: str) -> tuple[float, float]:
    """One param set governs both directions: SHORT uses the mirrored window."""
    if _is_long(direction):
        return lo, hi
    return 100.0 - hi, 100.0 - lo


# ---------------------------------------------------------------------------
# Entry gates — one per channel, each direction-aware.
# ---------------------------------------------------------------------------

def _passes_technicals(s: Snapshot, params: dict, context: dict | None = None,
                       direction: str = "LONG") -> bool:
    lo, hi = _mirror_rsi(params["rsi_entry_min"], params["rsi_entry_max"], direction)
    if not (lo <= s.rsi <= hi):
        return False
    if _is_long(direction):
        if not (s.close > s.sma20 > s.sma50):
            return False
        macd_ok = s.macd > s.macd_signal and (
            s.macd_hist > s.macd_hist_prev or s.macd_bullish_cross_recent)
        if not macd_ok or s.close < s.pivot:
            return False
    else:
        if not (s.close < s.sma20 < s.sma50):
            return False
        macd_ok = s.macd < s.macd_signal and (
            s.macd_hist < s.macd_hist_prev or s.macd_bearish_cross_recent)
        if not macd_ok or s.close > s.pivot:
            return False
    return _passes_toggles(s, params, context or {}, direction)


def _passes_pullback(s: Snapshot, params: dict, context: dict | None = None,
                     direction: str = "LONG") -> bool:
    """LONG: buy-the-dip to SMA20 inside an uptrend. SHORT: sell-the-rally
    to SMA20 inside a downtrend."""
    lo, hi = _mirror_rsi(params["pullback_rsi_min"], params["pullback_rsi_max"], direction)
    if not (lo <= s.rsi <= hi):
        return False
    touch = params["pullback_sma20_touch_pct"] / 100
    beyond = config.PULLBACK_MAX_CLOSE_BELOW_SMA20_PCT / 100
    if _is_long(direction):
        if not (s.sma20 > s.sma50 and s.close > s.sma50):
            return False
        if s.mom_20d < params["pullback_min_mom20"]:
            return False
        if s.mom_5d > params["pullback_max_mom5"]:
            return False
        if s.low > s.sma20 * (1 + touch):
            return False                      # never dipped to SMA20
        if s.close < s.sma20 * (1 - beyond):
            return False                      # broke through instead of holding
        if s.closes_below_sma20 > 1:
            return False
        if s.macd_hist < s.macd_hist_prev:
            return False                      # downward force still accelerating
    else:
        if not (s.sma20 < s.sma50 and s.close < s.sma50):
            return False
        if s.mom_20d > -params["pullback_min_mom20"]:
            return False
        if s.mom_5d < -params["pullback_max_mom5"]:
            return False
        if s.high < s.sma20 * (1 - touch):
            return False                      # never rallied to SMA20
        if s.close > s.sma20 * (1 + beyond):
            return False                      # broke above instead of rejecting
        if s.closes_above_sma20 > 1:
            return False
        if s.macd_hist > s.macd_hist_prev:
            return False                      # upward force still accelerating
    return _passes_toggles(s, params, context or {}, direction)


def _passes_orderflow(s: Snapshot, params: dict, context: dict | None = None,
                      direction: str = "LONG") -> bool:
    """Chaikin Money Flow proxy: building pressure in the trade's direction."""
    if _is_long(direction):
        if s.cmf < params["cmf_min"] or s.cmf <= s.cmf_prev:
            return False
    else:
        if s.cmf > -params["cmf_min"] or s.cmf >= s.cmf_prev:
            return False
    return _passes_toggles(s, params, context or {}, direction)


def _passes_liquidity_sweep(s: Snapshot, params: dict, context: dict | None = None,
                            direction: str = "LONG") -> bool:
    """LONG: sweep below the prior 10-bar low then reclaim strongly.
    SHORT: sweep above the prior 10-bar high then reject strongly."""
    day_range = s.high - s.low
    if day_range <= 0:
        return False
    if _is_long(direction):
        if s.close <= s.sma50:
            return False
        if s.low >= s.swing_low_10d_prior or s.close <= s.swing_low_10d_prior:
            return False
        reversal_strength = (s.close - s.low) / day_range
    else:
        if s.close >= s.sma50:
            return False
        if s.high <= s.swing_high_10d_prior or s.close >= s.swing_high_10d_prior:
            return False
        reversal_strength = (s.high - s.close) / day_range
    if reversal_strength < params["reversal_strength_min"]:
        return False
    return _passes_toggles(s, params, context or {}, direction)


def _passes_fvg(s: Snapshot, params: dict, context: dict | None = None,
                direction: str = "LONG") -> bool:
    """Retest of a recent unfilled 3-candle imbalance in trend context."""
    if _is_long(direction):
        if s.fvg_bull_bottom is None or s.fvg_bull_top is None:
            return False
        if s.close <= s.sma50:
            return False
        if not (s.fvg_bull_bottom <= s.low <= s.fvg_bull_top):
            return False
        if s.close <= s.fvg_bull_top:
            return False
    else:
        if s.fvg_bear_bottom is None or s.fvg_bear_top is None:
            return False
        if s.close >= s.sma50:
            return False
        if not (s.fvg_bear_bottom <= s.high <= s.fvg_bear_top):
            return False
        if s.close >= s.fvg_bear_bottom:
            return False
    return _passes_toggles(s, params, context or {}, direction)


def _passes_anchored_vwap(s: Snapshot, params: dict, context: dict | None = None,
                          direction: str = "LONG") -> bool:
    """LONG: fresh reclaim of the low-anchored VWAP. SHORT: fresh loss of
    the high-anchored VWAP."""
    tol = params["reclaim_tolerance_pct"] / 100
    if _is_long(direction):
        if s.anchored_vwap <= 0 or s.close_prev >= s.anchored_vwap:
            return False
        if s.close < s.anchored_vwap * (1 + tol):
            return False
    else:
        if s.anchored_vwap_high <= 0 or s.close_prev <= s.anchored_vwap_high:
            return False
        if s.close > s.anchored_vwap_high * (1 - tol):
            return False
    return _passes_toggles(s, params, context or {}, direction)


def _passes_volume_profile(s: Snapshot, params: dict, context: dict | None = None,
                           direction: str = "LONG") -> bool:
    """LONG: pullback holds the 60-bar POC as support. SHORT: rally is
    rejected at the POC as resistance."""
    tolerance = s.volume_poc * (params["touch_tolerance_pct"] / 100)
    if _is_long(direction):
        if s.close <= s.sma50:
            return False
        if s.low > s.volume_poc + tolerance:
            return False                      # never got close to the level
        if s.close < s.volume_poc - tolerance:
            return False                      # broke down rather than holding
    else:
        if s.close >= s.sma50:
            return False
        if s.high < s.volume_poc - tolerance:
            return False                      # never rallied to the level
        if s.close > s.volume_poc + tolerance:
            return False                      # broke above rather than rejecting
    return _passes_toggles(s, params, context or {}, direction)


def _passes_breakout_52w(s: Snapshot, params: dict, context: dict | None = None,
                         direction: str = "LONG") -> bool:
    """LONG: close at/near a fresh 252d high. SHORT: close at/near a fresh
    252d low. Volume-confirmed both ways."""
    tol = params["tolerance_pct"] / 100
    if _is_long(direction):
        if s.close < s.high_252d * (1 - tol):
            return False
    else:
        if s.close > s.low_252d * (1 + tol):
            return False
    if s.vol_ratio < params["min_vol_ratio"]:
        return False
    return _passes_toggles(s, params, context or {}, direction)


def _sentiment_allows(sent: float, direction: str) -> bool:
    """Directional veto: news can block a trade it argues against."""
    if _is_long(direction):
        return sent > config.SENTIMENT_ENTRY_MIN
    return sent < config.SENTIMENT_SHORT_ENTRY_MAX


# ---------------------------------------------------------------------------
# Ranking + rationale
# ---------------------------------------------------------------------------

def _rank_score(s: Snapshot, sentiment: float, direction: str) -> tuple[float, list[str]]:
    sign = 1 if _is_long(direction) else -1
    score = 2.0 * sentiment * sign
    notes = []
    if sentiment * sign > 0.2:
        notes.append(f"news tailwind ({sentiment:+.2f})")
    if s.vol_ratio > config.VOL_RATIO_BONUS_THRESHOLD:
        score += 1.0
        notes.append(f"volume surge ({s.vol_ratio:.1f}x)")
    if s.mom_5d * sign > 0:
        score += 1.0
        notes.append(f"5d momentum {s.mom_5d:+.1f}%")
    lo, hi = _mirror_rsi(*config.RSI_SWEETSPOT, direction)
    if lo <= s.rsi <= hi:
        score += 0.5
    pivot_dist = (s.close - s.pivot) / s.pivot * 100 * sign
    if 0 <= pivot_dist <= config.PIVOT_PROXIMITY_PCT:
        score += 0.5
        notes.append("fresh break of pivot")
    return score, notes


def _pullback_score(s: Snapshot, sentiment: float, direction: str) -> tuple[float, list[str]]:
    score, notes = _rank_score(s, sentiment, direction)
    # shallower pullbacks are healthier: bonus shrinks with distance from SMA20
    dip_depth = abs(s.close - s.sma20) / s.sma20 * 100
    score += max(0.0, 1.0 - dip_depth)
    return score, notes


def _tag(s: Snapshot, direction: str) -> str:
    spec = config.COMMODITIES[s.commodity]
    return f"{direction} {spec['trade_symbol']} ({spec['lot_desc']})"


def _technical_rationale(s, rr, sent, notes, direction):
    trend = "Uptrend (close>SMA20>SMA50)" if _is_long(direction) \
        else "Downtrend (close<SMA20<SMA50)"
    base = (f"[{_tag(s, direction)}] {trend}, RSI {s.rsi:.0f}, MACD aligned, "
            f"{'above' if _is_long(direction) else 'below'} pivot; R:R {rr:.1f}")
    return base + ("; " + ", ".join(notes) if notes else "")


def _pullback_rationale(s, rr, sent, notes, direction):
    move = "dipped to SMA20" if _is_long(direction) else "rallied to SMA20"
    trend = "uptrend intact" if _is_long(direction) else "downtrend intact"
    base = (f"[{_tag(s, direction)}] PULLBACK: {trend} (20d {s.mom_20d:+.1f}%), "
            f"{move} (5d {s.mom_5d:+.1f}%), RSI {s.rsi:.0f} reset; R:R {rr:.1f}")
    return base + ("; " + ", ".join(notes) if notes else "")


def _orderflow_rationale(s, rr, sent, notes, direction):
    trend = "rising" if _is_long(direction) else "falling"
    base = f"[{_tag(s, direction)}] ORDER FLOW (proxy): CMF {s.cmf:+.2f} {trend}; R:R {rr:.1f}"
    return base + ("; " + ", ".join(notes) if notes else "")


def _liquidity_sweep_rationale(s, rr, sent, notes, direction):
    if _is_long(direction):
        detail = f"swept {s.swing_low_10d_prior:.2f} low, reclaimed strong"
    else:
        detail = f"swept {s.swing_high_10d_prior:.2f} high, rejected strong"
    base = f"[{_tag(s, direction)}] LIQUIDITY SWEEP: {detail}; R:R {rr:.1f}"
    return base + ("; " + ", ".join(notes) if notes else "")


def _fvg_rationale(s, rr, sent, notes, direction):
    if _is_long(direction):
        zone = f"{s.fvg_bull_bottom:.2f}-{s.fvg_bull_top:.2f}"
    else:
        zone = f"{s.fvg_bear_bottom:.2f}-{s.fvg_bear_top:.2f}"
    base = f"[{_tag(s, direction)}] FAIR VALUE GAP: retest of {zone}; R:R {rr:.1f}"
    return base + ("; " + ", ".join(notes) if notes else "")


def _anchored_vwap_rationale(s, rr, sent, notes, direction):
    if _is_long(direction):
        detail = f"fresh reclaim of {s.anchored_vwap:.2f}"
    else:
        detail = f"fresh loss of {s.anchored_vwap_high:.2f}"
    base = f"[{_tag(s, direction)}] ANCHORED VWAP: {detail}; R:R {rr:.1f}"
    return base + ("; " + ", ".join(notes) if notes else "")


def _volume_profile_rationale(s, rr, sent, notes, direction):
    role = "support" if _is_long(direction) else "resistance"
    base = (f"[{_tag(s, direction)}] VOLUME PROFILE: {s.volume_poc:.2f} "
            f"Point-of-Control {role}; R:R {rr:.1f}")
    return base + ("; " + ", ".join(notes) if notes else "")


def _breakout_52w_rationale(s, rr, sent, notes, direction):
    if _is_long(direction):
        detail = f"near {s.high_252d:.2f} 52w high"
    else:
        detail = f"near {s.low_252d:.2f} 52w low"
    base = (f"[{_tag(s, direction)}] 52-WEEK {'BREAKOUT' if _is_long(direction) else 'BREAKDOWN'}: "
            f"{detail}, vol {s.vol_ratio:.1f}x; R:R {rr:.1f}")
    return base + ("; " + ", ".join(notes) if notes else "")


# ---------------------------------------------------------------------------
# EXPR channel — data-driven strategies discovered/mixed as safe expressions.
# Each variant's params_json carries {entry_expr, direction, ...}; the gate
# evaluates the expression (direction-explicit) through the whitelist-only AST
# interpreter. Runtime errors are already swallowed to False in eval_expr.
# ---------------------------------------------------------------------------

def _passes_expr(s: Snapshot, params: dict, context: dict | None = None,
                 direction: str = "LONG") -> bool:
    if direction != params.get("direction", "LONG"):
        return False
    expr = params.get("entry_expr")
    if not expr:
        return False
    return strategy_expr.eval_expr(expr, s)


def _expr_rationale(s, rr, sent, notes, direction):
    base = f"[{_tag(s, direction)}] DISCOVERED strategy; R:R {rr:.1f}"
    return base + ("; " + ", ".join(notes) if notes else "")


# ---------------------------------------------------------------------------
# Shared scan skeleton
# ---------------------------------------------------------------------------

def _gather_candidates(snapshots: dict[str, Snapshot], sentiments: dict[str, dict],
                       active: set[str], params: dict, context: dict, gate_fn,
                       rr_key: str, rationale_fn, score_fn=None) -> list[Candidate]:
    """Both directions per commodity: entry gate -> pivot-ladder target/stop ->
    reward:risk floor -> directional sentiment veto -> rank."""
    score_fn = score_fn or _rank_score
    candidates: list[Candidate] = []
    for commodity in config.WATCHLIST:
        s = snapshots.get(commodity)
        if s is None or commodity in active:
            continue
        for direction in ("LONG", "SHORT"):
            if not gate_fn(s, params, context, direction):
                continue

            target, stop = derive_target_stop(s, config.MIN_MOVE_PCT,
                                              config.MAX_RISK_PCT, direction)
            if target is None:
                continue
            sign = 1 if direction == "LONG" else -1
            move = sign * (target - s.close) / s.close * 100
            risk = sign * (s.close - stop) / s.close * 100
            if move < config.MIN_MOVE_PCT or risk <= 0:
                continue
            rr = move / risk
            if rr < params[rr_key]:
                continue

            sent = sentiments.get(commodity, {"score": 0.0}).get("score") or 0.0
            if not _sentiment_allows(sent, direction):
                continue

            score, notes = score_fn(s, sent, direction)
            rationale = rationale_fn(s, rr, sent, notes, direction)
            candidates.append(Candidate(s, direction, target, stop, rr, sent,
                                        score, rationale))
            break  # a commodity enters one direction only (first that passes)

    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates


def _scan_channel(conn: sqlite3.Connection, channel: str, snapshots: dict[str, Snapshot],
                  sentiments: dict[str, dict], date: str,
                  context: dict, top_n: int | None, max_per_day_default: int | None,
                  gate_fn, rr_key: str, rationale_fn, score_fn=None) -> list[dict]:
    """Loop every active variant of `channel`. Each variant trades a commodity
    independently: it only skips commodities IT already holds, so different
    variants (and directions) can hold the same commodity at once."""
    variants = db.get_active_strategies(conn, channel=channel)
    if not variants:
        variants = [{"variant_key": f"{channel}_seed", "params_json": None}]

    # commodities already held, keyed by the holding variant (channel column)
    held_by_variant: dict[str, set[str]] = {}
    for p in db.get_active_picks(conn):
        held_by_variant.setdefault(p["channel"], set()).add(p["commodity"])

    inserted: list[dict] = []
    for variant in variants:
        vk = variant["variant_key"]
        params = strategy_engine.resolve_params(channel, variant["params_json"])
        held = held_by_variant.setdefault(vk, set())
        candidates = _gather_candidates(snapshots, sentiments, held, params,
                                        context, gate_fn, rr_key, rationale_fn, score_fn)
        cap = top_n if top_n is not None else max_per_day_default
        chosen = candidates[:cap]
        inserted += _insert_candidates(conn, chosen, date, vk)
        held.update(c.snap.commodity for c in chosen)
    return inserted


_CHANNEL_SCANS = {
    "TECHNICAL": (config.MAX_NEW_PICKS_PER_DAY, _passes_technicals,
                  "min_reward_risk", _technical_rationale, None),
    "PULLBACK": (config.MAX_PULLBACK_PICKS_PER_DAY, _passes_pullback,
                 "pullback_min_reward_risk", _pullback_rationale, _pullback_score),
    "ORDERFLOW": (config.MAX_ORDERFLOW_PICKS_PER_DAY, _passes_orderflow,
                  "min_reward_risk", _orderflow_rationale, None),
    "LIQUIDITY_SWEEP": (config.MAX_LIQUIDITY_SWEEP_PICKS_PER_DAY, _passes_liquidity_sweep,
                        "min_reward_risk", _liquidity_sweep_rationale, None),
    "FVG": (config.MAX_FVG_PICKS_PER_DAY, _passes_fvg,
            "min_reward_risk", _fvg_rationale, None),
    "ANCHORED_VWAP": (config.MAX_ANCHORED_VWAP_PICKS_PER_DAY, _passes_anchored_vwap,
                      "min_reward_risk", _anchored_vwap_rationale, None),
    "VOLUME_PROFILE": (config.MAX_VOLUME_PROFILE_PICKS_PER_DAY, _passes_volume_profile,
                       "min_reward_risk", _volume_profile_rationale, None),
    "BREAKOUT_52W": (config.MAX_BREAKOUT_52W_PICKS_PER_DAY, _passes_breakout_52w,
                     "min_reward_risk", _breakout_52w_rationale, None),
    "EXPR": (config.MAX_EXPR_PICKS_PER_DAY, _passes_expr,
             "min_reward_risk", _expr_rationale, None),
}


def scan_channel_picks(conn: sqlite3.Connection, channel: str,
                       snapshots: dict[str, Snapshot], sentiments: dict[str, dict],
                       date: str, context: dict, top_n: int | None = None) -> list[dict]:
    """Scan one evolving channel (both directions, every active variant)."""
    max_default, gate_fn, rr_key, rationale_fn, score_fn = _CHANNEL_SCANS[channel]
    return _scan_channel(conn, channel, snapshots, sentiments, date,
                         context, top_n, max_default, gate_fn, rr_key,
                         rationale_fn, score_fn)


def scan_news_picks(conn: sqlite3.Connection, snapshots: dict[str, Snapshot],
                    sentiments: dict[str, dict], date: str,
                    top_n: int | None = None) -> list[dict]:
    """News-first channel, bidirectional: |sentiment| >= NEWS_SENTIMENT_MIN
    picks the direction, chart confirms with looser gates. NEWS stays a
    single fixed strategy (not part of the variant fleet)."""
    top_n = top_n if top_n is not None else config.MAX_NEWS_PICKS_PER_DAY
    active = {p["commodity"] for p in db.get_active_picks(conn)}

    candidates: list[Candidate] = []
    for commodity, sent_info in sentiments.items():
        if commodity in active or commodity not in config.WATCHLIST:
            continue
        s = snapshots.get(commodity)
        if s is None:
            continue
        sent = sent_info.get("score") or 0.0
        conf = sent_info.get("confidence") or 0.0
        if abs(sent) < config.NEWS_SENTIMENT_MIN or conf < config.NEWS_CONFIDENCE_MIN:
            continue
        direction = "LONG" if sent > 0 else "SHORT"

        # chart confirmation (looser than technical channel)
        if direction == "LONG":
            if s.close <= s.sma20 or s.rsi > config.NEWS_RSI_MAX:
                continue
        else:
            if s.close >= s.sma20 or s.rsi < 100 - config.NEWS_RSI_MAX:
                continue

        target, stop = derive_target_stop(s, config.MIN_MOVE_PCT,
                                          config.MAX_RISK_PCT, direction)
        if target is None:
            continue
        sign = 1 if direction == "LONG" else -1
        move = sign * (target - s.close) / s.close * 100
        risk = sign * (s.close - stop) / s.close * 100
        if move < config.MIN_MOVE_PCT or risk <= 0:
            continue
        rr = move / risk
        if rr < config.NEWS_MIN_REWARD_RISK:
            continue

        summary = (sent_info.get("summary") or "").strip()
        rationale = (f"[{_tag(s, direction)}] NEWS CATALYST ({sent:+.2f}, "
                     f"conf {conf:.0%}): {summary} | Chart confirms: RSI {s.rsi:.0f}, "
                     f"R:R {rr:.1f}")
        candidates.append(Candidate(s, direction, target, stop, rr, sent,
                                    abs(sent) * conf, rationale))

    candidates.sort(key=lambda c: c.score, reverse=True)
    return _insert_candidates(conn, candidates[:top_n], date, "NEWS")


def _insert_candidates(conn: sqlite3.Connection, candidates: list[Candidate],
                       date: str, channel: str) -> list[dict]:
    inserted = []
    for c in candidates:
        spec = config.COMMODITIES[c.snap.commodity]
        pick = {
            "commodity": c.snap.commodity,
            "direction": c.direction,
            "trade_symbol": spec["trade_symbol"],
            "entry_date": date,
            "entry_price": round(c.snap.close, 2),
            "target_price": round(c.target, 2),
            "stop_price": round(c.stop, 2),
            "pivot": round(c.snap.pivot, 2), "r1": round(c.snap.r1, 2),
            "r2": round(c.snap.r2, 2), "s1": round(c.snap.s1, 2), "s2": round(c.snap.s2, 2),
            "rsi_at_entry": round(c.snap.rsi, 1),
            "macd_hist_at_entry": round(c.snap.macd_hist, 4),
            "sentiment_at_entry": round(c.sentiment, 2),
            "rationale": c.rationale,
            "channel": channel,
        }
        pick_id = db.insert_pick(conn, pick)
        if pick_id:
            pick["id"] = pick_id
            pick["reward_risk"] = round(c.reward_risk, 2)
            inserted.append(pick)
    return inserted
