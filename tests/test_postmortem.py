"""Reflective post-mortem: guards (disabled / no-LLM / too-few / once-a-day),
prompt content, lesson persistence + sanitisation, and the format_for_prompt
block that steers discovery/proposals. The LLM call is monkeypatched so this is
deterministic and offline."""
import json

import config
from mcxbot import db, postmortem


def _conn():
    c = db.connect(":memory:")
    db.ensure_paper_book(c)
    return c


def _closed_pick(conn, commodity="GOLD", direction="LONG", entry=100.0,
                 exit_price=97.0, status="STOPPED_OUT", channel="ORDERFLOW_seed",
                 reason="Hit stop loss (support broken)", entry_date="2026-07-01",
                 exit_date="2026-07-03"):
    pid = db.insert_pick(conn, {
        "commodity": commodity, "direction": direction, "trade_symbol": "X",
        "entry_date": entry_date, "entry_price": entry, "target_price": 110.0,
        "stop_price": 95.0, "channel": channel, "rationale": "t",
        "rsi_at_entry": 61.0, "sentiment_at_entry": 0.3,
    })
    db.close_pick(conn, pid, status, exit_date, exit_price, reason)
    return pid


_LESSONS = {"summary": "Longs bought strength and got stopped in a risk-off tape.",
            "failure_patterns": [{"pattern": "LIQUIDITY_SWEEP shorts fail in low VIX",
                                  "evidence": "3 of 4 stopped out"}],
            "avoid": ["chasing 52w highs into high VIX", "tight stops on crude"],
            "seek": ["pullback-to-SMA20 longs", "orderflow confirmation"]}


def test_diagnose_persists_and_returns_lessons(monkeypatch):
    conn = _conn()
    for i in range(4):
        _closed_pick(conn, exit_date=f"2026-07-0{i + 2}")
    monkeypatch.setattr(postmortem, "_call_claude", lambda prompt, warnings: dict(_LESSONS))

    res = postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)

    assert res["skipped"] is None
    assert res["trades_analyzed"] == 4 and res["losers"] == 4
    assert "pullback-to-SMA20 longs" in res["seek"]
    row = db.get_latest_trade_lessons(conn)
    assert row["date"] == "2026-07-05"
    assert json.loads(row["avoid"])[0].startswith("chasing 52w")


def test_prompt_carries_trades_and_reasons(monkeypatch):
    conn = _conn()
    _closed_pick(conn, reason="Setup broken: closed below SMA20 for 3 days")
    _closed_pick(conn, commodity="SILVER")
    _closed_pick(conn, commodity="CRUDEOIL")
    seen = {}

    def _spy(prompt, warnings):
        seen["prompt"] = prompt
        return dict(_LESSONS)

    monkeypatch.setattr(postmortem, "_call_claude", _spy)
    postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    assert "CLOSED TRADES" in seen["prompt"]
    assert "Setup broken: closed below SMA20" in seen["prompt"]
    assert "GOLD LONG [ORDERFLOW_seed]" in seen["prompt"]


def test_skips_when_too_few_trades(monkeypatch):
    conn = _conn()
    _closed_pick(conn)  # only 1, below POSTMORTEM_MIN_CLOSED
    called = {"n": 0}
    monkeypatch.setattr(postmortem, "_call_claude",
                        lambda p, w: called.__setitem__("n", called["n"] + 1) or {})
    res = postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    assert "closed trades" in res["skipped"] and called["n"] == 0


def test_skips_without_llm():
    conn = _conn()
    for i in range(4):
        _closed_pick(conn, exit_date=f"2026-07-0{i + 2}")
    res = postmortem.diagnose(conn, "2026-07-05", [], use_llm=False)
    assert res["skipped"] == "no LLM this run"


def test_once_per_day_guard(monkeypatch):
    conn = _conn()
    for i in range(4):
        _closed_pick(conn, exit_date=f"2026-07-0{i + 2}")
    monkeypatch.setattr(postmortem, "_call_claude", lambda p, w: dict(_LESSONS))
    postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    res2 = postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    assert res2["skipped"] == "already ran today"


def test_disabled_is_noop(monkeypatch):
    conn = _conn()
    monkeypatch.setattr(config, "POSTMORTEM_ENABLED", False)
    res = postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    assert res["skipped"] == "post-mortem disabled"


def test_unparsable_reply_writes_nothing(monkeypatch):
    conn = _conn()
    for i in range(4):
        _closed_pick(conn, exit_date=f"2026-07-0{i + 2}")
    monkeypatch.setattr(postmortem, "_call_claude", lambda p, w: None)
    res = postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    assert res["skipped"] == "LLM unavailable or reply unparsable"
    assert db.get_latest_trade_lessons(conn) is None


def test_format_for_prompt_blocks():
    assert postmortem.format_for_prompt(None) == ""


def test_format_for_prompt_renders_avoid_seek(monkeypatch):
    conn = _conn()
    db.insert_trade_lessons(conn, {
        "date": "2026-07-05", "trades_analyzed": 4, "losers": 3,
        "summary": "Chased strength.", "failure_patterns": "[]",
        "avoid": json.dumps(["chasing 52w highs"]),
        "seek": json.dumps(["pullback longs"]), "model": "sonnet"})
    text = postmortem.format_for_prompt(db.get_latest_trade_lessons(conn))
    assert "AVOID: chasing 52w highs" in text
    assert "SEEK: pullback longs" in text
    assert "2026-07-05" in text


def test_sanitize_clamps_and_coerces():
    messy = {"summary": "x" * 999, "failure_patterns": "not a list",
             "avoid": ["a", "", "b", "c", "d", "e", "f"], "seek": "nope"}
    clean = postmortem._sanitize(messy)
    assert len(clean["summary"]) <= 600
    assert clean["failure_patterns"] == []
    assert len(clean["avoid"]) == 5 and "" not in clean["avoid"]
    assert clean["seek"] == []
    assert clean["avoid_fields"] == [] and clean["seek_fields"] == []


def test_sanitize_keeps_only_real_indicator_fields():
    clean = postmortem._sanitize({
        "avoid_fields": ["rsi", "not_a_field", "cmf", "rsi"],   # dupe + junk
        "seek_fields": ["sma20", 123, "high_252d"]})
    assert clean["avoid_fields"] == ["rsi", "cmf"]              # junk + dupe dropped
    assert clean["seek_fields"] == ["sma20", "high_252d"]


def test_field_bias_reads_stored_fields():
    conn = _conn()
    db.insert_trade_lessons(conn, {
        "date": "2026-07-05", "trades_analyzed": 5, "losers": 3,
        "summary": "s", "failure_patterns": "[]", "avoid": "[]", "seek": "[]",
        "avoid_fields": json.dumps(["rsi", "bogus"]),
        "seek_fields": json.dumps(["cmf"]), "model": "sonnet"})
    seek, avoid = postmortem.field_bias(db.get_latest_trade_lessons(conn))
    assert seek == {"cmf"} and avoid == {"rsi"}   # bogus field filtered out


def test_field_bias_none_is_empty():
    assert postmortem.field_bias(None) == (set(), set())


def test_diagnose_persists_structured_fields(monkeypatch):
    conn = _conn()
    for i in range(4):
        _closed_pick(conn, exit_date=f"2026-07-0{i + 2}")
    reply = dict(_LESSONS, avoid_fields=["rsi"], seek_fields=["cmf", "sma20"])
    monkeypatch.setattr(postmortem, "_call_claude", lambda p, w: reply)
    res = postmortem.diagnose(conn, "2026-07-05", [], use_llm=True)
    assert res["avoid_fields"] == ["rsi"] and res["seek_fields"] == ["cmf", "sma20"]
    seek, avoid = postmortem.field_bias(db.get_latest_trade_lessons(conn))
    assert seek == {"cmf", "sma20"} and avoid == {"rsi"}
