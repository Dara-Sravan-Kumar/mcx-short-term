"""Daily orchestration of the discovery + synthesis pipeline.

Once per day (guarded by the discovery_log): run the web discoverer (Phase 3)
and the genetic mixer (Phase 4), push every candidate through the backtest gate
(Phase 2), and REGISTER the survivors into the live EXPR fleet up to the daily
throttle and the EXPR fleet ceiling. Every outcome (registered / rejected /
flagged) is written to discovery_log for the dashboard. Registered variants then
compete in the same self-evolving fleet as everything else.
"""
from __future__ import annotations

import json

import config
from mcxbot import (db, discovery, strategy_engine, strategy_gate, strategy_mixer)


def _active_expr_specs(conn) -> list[dict]:
    specs = []
    for row in db.get_active_strategies(conn, channel="EXPR"):
        try:
            spec = json.loads(row["params_json"]) if row["params_json"] else {}
        except (json.JSONDecodeError, TypeError):
            spec = {}
        if isinstance(spec, dict) and spec.get("entry_expr"):
            specs.append(dict(spec, variant_key=row["variant_key"]))
    return specs


def _pool_by_fitness(conn, specs) -> list[dict]:
    stats = db.get_strategy_ledger_stats(conn)

    def fitness(s):
        st = stats.get(s["variant_key"])
        if not st or st.get("closed", 0) == 0:
            return 1.0                          # neutral for un-tested
        pf = st.get("profit_factor")
        return 2.0 if pf is None else max(0.1, pf)

    return sorted(specs, key=fitness, reverse=True)


def _log_row(date, kind, spec, stats=None, variant_key=None,
             needs_indicator="", origin=None) -> dict:
    stats = stats or {}
    return {
        "date": date, "kind": kind,
        "origin": origin or spec.get("source", ""),
        "name": spec.get("name", ""), "direction": spec.get("direction", ""),
        "entry_expr": spec.get("entry_expr", ""),
        "needs_indicator": needs_indicator,
        "gate_passed": None if kind == "FLAGGED" else int(stats.get("passed", False)),
        "gate_reason": stats.get("reason", ""),
        "gate_trades": stats.get("trades"),
        "gate_oos_pf": stats.get("oos_profit_factor"),
        "variant_key": variant_key,
        "source_url": spec.get("source_url", ""),
        "rationale": spec.get("rationale", ""),
    }


def _gate_and_register(conn, candidates, histories, snaps_cache, limit, date,
                       warnings, seen: set) -> list[str]:
    registered: list[str] = []
    for spec in candidates:
        if len(registered) >= limit:
            break
        expr = spec.get("entry_expr", "")
        if not expr or expr in seen:
            continue
        passed, stats = strategy_gate.passes_gate(spec, histories, snaps_cache, warnings)
        if not passed:
            db.insert_discovery_log(conn, _log_row(date, "REJECTED", spec, stats))
            seen.add(expr)                       # don't re-gate the same reject today
            continue
        variant_key = strategy_engine._next_variant_key(conn, "EXPR")
        stored = {k: spec[k] for k in
                  ("entry_expr", "direction", "min_reward_risk", "source", "rationale")
                  if k in spec}
        db.insert_strategy(conn, {
            "channel": "EXPR", "variant_key": variant_key,
            "params_json": json.dumps(stored), "retirable": 1,
            "origin": spec.get("source", "discovery"),
            "parent_variant_key": None,
            "generation_rationale": spec.get("rationale", ""),
        })
        db.insert_discovery_log(conn, _log_row(date, "REGISTERED", spec, stats, variant_key))
        seen.add(expr)
        registered.append(variant_key)
    return registered


def run_pipeline(conn, histories: dict, date: str, warnings: list,
                 use_llm: bool = True, lessons_text: str = "",
                 seek_fields: set | None = None,
                 avoid_fields: set | None = None) -> dict:
    """Once/day: discover + breed + gate + register. Returns a summary dict.

    lessons_text steers the web discoverer's search; seek_fields/avoid_fields
    (also from the post-mortem) bias the genetic mixer's gene library."""
    result = {"registered": [], "flagged": [], "rejected": 0,
              "web_candidates": 0, "offspring": 0, "skipped": None}
    if not config.DISCOVERY_ENABLED:
        result["skipped"] = "discovery disabled"
        return result
    if db.count_discovery_runs_today(conn, date) > 0:
        result["skipped"] = "already ran today"
        return result
    room = config.EXPR_FLEET_MAX - len(db.get_active_strategies(conn, channel="EXPR"))
    if room <= 0:
        result["skipped"] = "EXPR fleet full"
        return result

    snaps_cache = strategy_gate.build_snaps_cache(histories)
    seen = {s["entry_expr"] for s in _active_expr_specs(conn)}

    # Phase 3 — web discovery (needs the LLM/CLI; skipped on --skip-news runs)
    candidates, flagged = ([], [])
    if use_llm:
        candidates, flagged = discovery.discover(warnings, lessons_text=lessons_text)
    result["web_candidates"] = len(candidates)
    for f in flagged:
        db.insert_discovery_log(conn, _log_row(
            date, "FLAGGED", {"name": f.get("name", ""), "rationale": f.get("rationale", ""),
                              "source_url": f.get("source_url", "")},
            needs_indicator=f.get("needs_indicator", ""),
            origin=f"web:{f.get('lane', '?')}"))
    result["flagged"] = flagged

    web_reg = _gate_and_register(
        conn, candidates, histories, snaps_cache,
        min(config.DISCOVERY_MAX_NEW_PER_DAY, room), date, warnings, seen)
    room -= len(web_reg)

    # Phase 4 — genetic mixer (no LLM needed; runs even on cold EXPR pool)
    mix_reg: list[str] = []
    if room > 0:
        pool = _pool_by_fitness(conn, _active_expr_specs(conn))
        offspring = strategy_mixer.breed(
            pool, config.MIXER_MAX_NEW_PER_DAY * 5,
            seek_fields=seek_fields, avoid_fields=avoid_fields)
        result["offspring"] = len(offspring)
        mix_reg = _gate_and_register(
            conn, offspring, histories, snaps_cache,
            min(config.MIXER_MAX_NEW_PER_DAY, room), date, warnings, seen)

    result["registered"] = web_reg + mix_reg
    result["rejected"] = conn.execute(
        "SELECT COUNT(*) FROM discovery_log WHERE date=? AND kind='REJECTED'",
        (date,)).fetchone()[0]
    return result
