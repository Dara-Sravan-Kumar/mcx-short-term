"""Sentiment module: prompt construction, JSON extraction, event sanitizing,
caching + commodity_events writes. The Claude CLI is monkeypatched — no
subprocess calls."""
import json

import pytest

from mcxbot import db, sentiment


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


HEADLINES = {"GOLD": [{"title": "Central banks keep buying gold",
                       "publisher": "X", "date": "2026-07-08"}],
             "CRUDEOIL": []}
GLOBAL = [{"title": "Fed signals a cut", "publisher": "Y", "date": "2026-07-08"}]


def test_prompt_includes_macro_global_and_commodity_blocks():
    prompt = sentiment._build_prompt(list(HEADLINES.items()), GLOBAL,
                                     {"dxy_regime": "DOWNTREND", "vix": None})
    assert '<commodity key="GOLD"' in prompt
    assert "Central banks keep buying gold" in prompt
    assert "Fed signals a cut" in prompt
    assert "DOWNTREND" in prompt
    assert "vix" not in prompt          # None fields dropped from the snapshot
    assert "(no recent headlines found)" in prompt   # CRUDEOIL empty block


def test_extract_json_array_tolerates_fences_and_prose():
    text = 'Here you go:\n```json\n[{"commodity": "GOLD", "score": 0.5}]\n```'
    assert sentiment._extract_json_array(text) == [{"commodity": "GOLD", "score": 0.5}]
    assert sentiment._extract_json_array("no json here") is None


def test_sanitize_events_filters_unknown_types():
    raw = [
        {"type": "CENTRAL_BANK", "direction": "BULLISH", "note": "buying"},
        {"type": "MADE_UP", "direction": "BULLISH", "note": "x"},
        {"type": "OPEC", "direction": "sideways", "note": "y"},
        "not a dict",
    ]
    out = sentiment._sanitize_events(raw)
    assert [e["type"] for e in out] == ["CENTRAL_BANK", "OPEC"]
    assert out[1]["direction"] == "NEUTRAL"   # bad direction normalized


def test_score_commodities_caches_and_records_events(conn, monkeypatch):
    monkeypatch.setattr(sentiment, "_call_claude_cli", lambda p, w: [
        {"commodity": "GOLD", "score": 0.7, "confidence": 0.8,
         "summary": "CB buying", "events": [
             {"type": "CENTRAL_BANK", "direction": "BULLISH", "note": "PBoC adds"}]},
        {"commodity": "CRUDEOIL", "score": -0.4, "confidence": 0.6,
         "summary": "OPEC output up", "events": [
             {"type": "OPEC", "direction": "BEARISH", "note": "quota hike"}]},
    ])
    monkeypatch.setattr(sentiment.shutil, "which", lambda x: "claude")

    key = "2026-07-08:0900"
    out = sentiment.score_commodities(conn, key, HEADLINES, GLOBAL, [], use_llm=True)
    assert out["GOLD"]["score"] == 0.7
    assert out["CRUDEOIL"]["score"] == -0.4

    # cached in sentiment_log with event_tags JSON
    row = db.get_sentiment(conn, "GOLD", key)
    assert row["source"] == "claude_cli"
    assert json.loads(row["event_tags"])[0]["type"] == "CENTRAL_BANK"

    # events landed in commodity_events under the split key
    events = db.get_events_for_slot(conn, "2026-07-08", "0900")
    assert {e["commodity"] for e in events} == {"GOLD", "CRUDEOIL"}

    # second call hits the cache — CLI must NOT be called again
    monkeypatch.setattr(sentiment, "_call_claude_cli",
                        lambda p, w: pytest.fail("CLI called despite cache"))
    cached = sentiment.score_commodities(conn, key, HEADLINES, GLOBAL, [], use_llm=True)
    assert cached["GOLD"]["score"] == 0.7
    assert cached["GOLD"]["events"][0]["type"] == "CENTRAL_BANK"


def test_score_commodities_neutral_fallback_without_llm(conn):
    out = sentiment.score_commodities(conn, "2026-07-08:0900", HEADLINES, GLOBAL,
                                      [], use_llm=False)
    assert out["GOLD"]["score"] == 0.0
    assert out["GOLD"]["source"] == "neutral_fallback"
    # fallback is cached too
    assert db.get_sentiment(conn, "GOLD", "2026-07-08:0900")["source"] == "neutral_fallback"


def test_neutral_fallback_is_rescored_when_llm_available(conn, monkeypatch):
    # a --no-llm run caches neutral placeholders for the slot...
    sentiment.score_commodities(conn, "2026-07-08:0900", {"GOLD": []}, [], [],
                                use_llm=False)
    assert db.get_sentiment(conn, "GOLD", "2026-07-08:0900")["source"] == "neutral_fallback"
    # ...a later LLM-enabled run on the SAME slot must re-score, not serve it
    monkeypatch.setattr(sentiment, "_call_claude_cli", lambda p, w: [
        {"commodity": "GOLD", "score": 0.6, "confidence": 0.7, "summary": "s",
         "events": []}])
    monkeypatch.setattr(sentiment.shutil, "which", lambda x: "claude")
    out = sentiment.score_commodities(conn, "2026-07-08:0900", {"GOLD": []}, [], [],
                                      use_llm=True)
    assert out["GOLD"]["score"] == 0.6
    assert db.get_sentiment(conn, "GOLD", "2026-07-08:0900")["source"] == "claude_cli"


def test_rescoring_same_slot_replaces_events_not_duplicates(conn, monkeypatch):
    responses = [
        {"commodity": "GOLD", "score": 0.5, "confidence": 0.5, "summary": "s",
         "events": [{"type": "WAR", "direction": "BULLISH", "note": "n"}]},
    ]
    monkeypatch.setattr(sentiment, "_call_claude_cli", lambda p, w: responses)
    monkeypatch.setattr(sentiment.shutil, "which", lambda x: "claude")
    sentiment.score_commodities(conn, "2026-07-08:0900", {"GOLD": []}, [], [],
                                use_llm=True)
    # wipe cache row to force a re-score of the same slot
    conn.execute("DELETE FROM sentiment_log")
    conn.commit()
    sentiment.score_commodities(conn, "2026-07-08:0900", {"GOLD": []}, [], [],
                                use_llm=True)
    events = db.get_events_for_slot(conn, "2026-07-08", "0900")
    assert len(events) == 1   # replaced, not duplicated
