"""Integration: the daily orchestrator gates candidates, registers survivors as
EXPR fleet variants (respecting the throttle + once/day guard), logs every
outcome, and flags 'needs indicator' reports without registering them."""
from mcxbot import db, discovery, discovery_pipeline, strategy_gate


def _conn():
    c = db.connect(":memory:")
    db.ensure_paper_book(c)
    return c


def _good_candidate(name="A", expr="rsi > 55 and close > sma20"):
    return {"entry_expr": expr, "direction": "LONG", "min_reward_risk": 1.5,
            "source": "web:top", "name": name, "rationale": "r", "source_url": "u"}


def test_pipeline_registers_gated_candidate_and_flags(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(strategy_gate, "build_snaps_cache", lambda h: {})
    monkeypatch.setattr(strategy_gate, "passes_gate",
                        lambda spec, h, c=None, w=None:
                        (True, {"passed": True, "reason": "ok", "trades": 20,
                                "oos_profit_factor": 1.8}))
    monkeypatch.setattr(discovery, "discover", lambda warnings=None, lessons_text="": (
        [_good_candidate()],
        [{"name": "COT reversal", "needs_indicator": "COT positioning",
          "lane": "latest", "source_url": "", "rationale": "commercials"}]))

    res = discovery_pipeline.run_pipeline(conn, {}, "2026-07-12", [], use_llm=True)

    assert len(res["registered"]) >= 1
    exprs = db.get_active_strategies(conn, channel="EXPR")
    assert len(exprs) >= 1 and exprs[0]["channel"] == "EXPR"
    kinds = {r["kind"] for r in db.get_discovery_log(conn)}
    assert "REGISTERED" in kinds and "FLAGGED" in kinds


def test_rejected_candidate_is_logged_not_registered(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(strategy_gate, "build_snaps_cache", lambda h: {})
    monkeypatch.setattr(strategy_gate, "passes_gate",
                        lambda spec, h, c=None, w=None:
                        (False, {"passed": False, "reason": "OOS PF 0.4 < 1.2",
                                 "trades": 15, "oos_profit_factor": 0.4}))
    monkeypatch.setattr(discovery, "discover",
                        lambda warnings=None, lessons_text="": ([_good_candidate()], []))

    res = discovery_pipeline.run_pipeline(conn, {}, "2026-07-12", [], use_llm=True)
    assert res["registered"] == [] and res["rejected"] >= 1
    assert not db.get_active_strategies(conn, channel="EXPR")
    rejected = db.get_discovery_log(conn, kind="REJECTED")
    assert rejected and "OOS" in rejected[0]["gate_reason"]


def test_web_throttle_caps_registrations(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(strategy_gate, "build_snaps_cache", lambda h: {})
    monkeypatch.setattr(strategy_gate, "passes_gate",
                        lambda spec, h, c=None, w=None: (True, {"passed": True}))
    many = [_good_candidate(f"c{i}", f"rsi > {50 + i} and close > sma20")
            for i in range(6)]
    monkeypatch.setattr(discovery, "discover", lambda warnings=None, lessons_text="": (many, []))
    import config
    monkeypatch.setattr(config, "MIXER_MAX_NEW_PER_DAY", 0)   # isolate web lane

    res = discovery_pipeline.run_pipeline(conn, {}, "2026-07-12", [], use_llm=True)
    assert len(res["registered"]) == config.DISCOVERY_MAX_NEW_PER_DAY


def test_once_per_day_guard(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(strategy_gate, "build_snaps_cache", lambda h: {})
    monkeypatch.setattr(strategy_gate, "passes_gate",
                        lambda spec, h, c=None, w=None: (True, {"passed": True}))
    monkeypatch.setattr(discovery, "discover",
                        lambda warnings=None, lessons_text="": ([_good_candidate()], []))
    discovery_pipeline.run_pipeline(conn, {}, "2026-07-12", [], use_llm=True)
    res2 = discovery_pipeline.run_pipeline(conn, {}, "2026-07-12", [], use_llm=True)
    assert res2["skipped"] == "already ran today"
