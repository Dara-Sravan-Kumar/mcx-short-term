"""Phase 3 discoverer: two-lane querying + correct classification of each
returned strategy into gate-ready candidate vs. flagged 'needs indicator X'.
The live LLM call is injected so this is deterministic and offline."""
import config
from mcxbot import discovery


def _fake_llm(items_by_lane):
    """Return a _caller that yields canned items; records which prompts ran."""
    calls = {"prompts": []}

    def caller(prompt, warnings, use_tools=True):
        calls["prompts"].append(prompt)
        # alternate lanes by call order (top first, then latest)
        idx = len(calls["prompts"]) - 1
        return items_by_lane[idx] if idx < len(items_by_lane) else []

    caller.calls = calls
    return caller


def test_both_lanes_are_queried():
    caller = _fake_llm([[], []])
    discovery.discover(_caller=caller)
    assert len(caller.calls["prompts"]) == len(discovery.QUERY_LANES)  # top + latest
    # horizon filter is baked into the prompt
    assert "REJECT intraday" in caller.calls["prompts"][0]
    assert "swing" in caller.calls["prompts"][0].lower()


def test_expressible_strategy_becomes_candidate():
    items = [[{"name": "52w breakout pullback", "direction": "LONG",
               "entry_expr": "close > high_252d * 0.98 and vol_ratio > 1.3",
               "needs_indicator": "", "rationale": "breakout retest",
               "source_url": "http://x"}], []]
    cands, flagged = discovery.discover(_caller=_fake_llm(items))
    assert len(cands) == 1 and not flagged
    c = cands[0]
    assert c["direction"] == "LONG" and c["source"] == "web:top"
    assert c["entry_expr"].startswith("close > high_252d")


def test_needs_indicator_is_flagged_not_registered():
    items = [[{"name": "COT extreme reversal", "direction": "LONG",
               "entry_expr": "", "needs_indicator": "COT net positioning",
               "rationale": "commercials net long"}], []]
    cands, flagged = discovery.discover(_caller=_fake_llm(items))
    assert not cands and len(flagged) == 1
    assert "COT" in flagged[0]["needs_indicator"]


def test_unsafe_or_unknown_field_is_flagged():
    items = [[{"name": "sneaky", "direction": "LONG",
               "entry_expr": "__import__('os') and rsi > 5",
               "needs_indicator": ""},
              {"name": "unknown field", "direction": "SHORT",
               "entry_expr": "seasonality_score < -1", "needs_indicator": ""}], []]
    cands, flagged = discovery.discover(_caller=_fake_llm(items))
    assert not cands and len(flagged) == 2
    assert any("unexpressible" in f["needs_indicator"] for f in flagged)


def test_disabled_discovery_returns_empty(monkeypatch):
    monkeypatch.setattr(config, "DISCOVERY_ENABLED", False)
    called = _fake_llm([[{"name": "x", "entry_expr": "rsi > 5", "direction": "LONG"}]])
    cands, flagged = discovery.discover(_caller=called)
    assert cands == [] and flagged == [] and not called.calls["prompts"]
