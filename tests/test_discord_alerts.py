"""Discord embeds: direction badges, lots/margin rendering, chunk limits,
quiet-run logic. No HTTP calls."""
import config
from mcxbot import discord_alerts as da


def test_chunk_embeds_respects_limits():
    embeds = [{"title": "t" * 100, "description": "d" * 900} for _ in range(25)]
    chunks = da._chunk_embeds(embeds)
    assert sum(len(c) for c in chunks) == 25
    for chunk in chunks:
        assert len(chunk) <= 10
        size = sum(len(str(e.get("title", ""))) + len(str(e.get("description", "")))
                   for e in chunk)
        assert size <= 6000


def test_picks_embeds_show_direction_and_contract():
    picks = [{
        "commodity": "CRUDEOIL", "direction": "SHORT", "trade_symbol": "CRUDEOILM",
        "channel": "TECHNICAL_seed", "entry_price": 7000.0, "target_price": 6800.0,
        "stop_price": 7100.0, "reward_risk": 2.0, "rsi_at_entry": 40.0,
        "sentiment_at_entry": -0.4, "rationale": "downtrend",
    }]
    embeds = da.build_picks_embeds("2026-07-08", [], picks, [])
    text = str(embeds)
    assert ":arrow_down: SHORT" in text
    assert "CRUDEOILM" in text
    assert ":oil_drum:" in text


def test_paper_embeds_show_lots_and_margin():
    entries = [{
        "action": "OPEN", "commodity": "GOLD", "direction": "LONG",
        "strategy": "NEWS", "trade_symbol": "GOLDM", "lots": 1,
        "lot_desc": "100 g", "fill_price": 75000.0, "margin_blocked": 60000.0,
        "charges": 40.0, "target_price": 76000.0, "stop_price": 74500.0,
        "reward_risk": 2.0, "cash_after": 439960.0, "rationale": "r", "note": "n",
    }]
    book = {"equity": 500000.0, "total_return_pct": 0.0, "starting_cash": 500000.0,
            "cash": 439960.0, "margin_blocked": 60000.0, "margin_utilization_pct": 12.0,
            "unrealized_pnl": 0.0, "realized_pnl_cum": 0.0, "open_positions": [],
            "strategy_stats": {}}
    embeds = da.build_paper_embeds("2026-07-08", entries, [], book)
    text = str(embeds)
    assert "1 lot(s) GOLDM (100 g)" in text
    assert "Margin blocked" in text
    assert "12% utilization" in text


def test_macro_embed_renders_context_and_events():
    ctx = {"dxy_close": 104.5, "dxy_regime": "UPTREND", "dxy_return_pct": 0.3,
           "us10y_yield": 4.2, "sp500_return_pct": -2.5, "usdinr": 84.1,
           "usdinr_return_pct": 0.1, "vix": 25.0, "vix_regime": "HIGH",
           "risk_off": True, "global_crash": True}
    events = [{"commodity": "GOLD", "event_type": "CENTRAL_BANK",
               "direction_hint": "BULLISH", "note": "PBoC adds reserves"}]
    embeds = da.build_macro_embed("2026-07-08", ctx, events)
    text = str(embeds)
    assert "RISK-OFF" in text and "GLOBAL CRASH" in text
    assert "CENTRAL_BANK" in text and "PBoC" in text


def test_has_reportable_activity_ignores_skips():
    skips = [{"action": "SKIP", "commodity": "NICKEL"}]
    assert not da.has_reportable_activity([], [], skips, [], [])
    opens = [{"action": "OPEN", "commodity": "GOLD"}]
    assert da.has_reportable_activity([], [], opens, [], [])
    assert da.has_reportable_activity([], [], [], [], [{"type": "retired"}])


def test_send_report_unconfigured_degrades(monkeypatch):
    monkeypatch.delenv("DISCORD_MCX_BOT_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_MCX_PICKS_CHANNEL_ID", raising=False)
    warnings = []
    status = da.send_report("2026-07-08", [], [], [], {}, warnings)
    assert status == "not configured"
    assert any("Discord not configured" in w for w in warnings)


def test_every_commodity_has_an_icon():
    for commodity in config.COMMODITIES:
        assert da._icon(commodity) != ":package:", commodity


def test_login_reminder_sends_and_records(monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_MCX_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_MCX_PAPER_CHANNEL_ID", "chan")
    state = tmp_path / ".login_reminder_sent"
    monkeypatch.setattr(da, "_login_reminder_state", lambda: state)
    captured = {}

    def fake_post(token, channel, payload, warnings):
        captured["channel"] = channel
        captured["payload"] = payload
        return True

    monkeypatch.setattr(da, "_post", fake_post)
    assert da.send_login_reminder([]) == "sent"
    assert captured["channel"] == "chan"
    assert "FROZEN" in str(captured["payload"])
    assert state.exists()  # timestamp recorded for throttling


def test_login_reminder_throttled_within_the_hour(monkeypatch, tmp_path):
    from datetime import datetime
    monkeypatch.setenv("DISCORD_MCX_BOT_TOKEN", "tok")
    monkeypatch.setenv("DISCORD_MCX_PAPER_CHANNEL_ID", "chan")
    state = tmp_path / ".login_reminder_sent"
    state.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    monkeypatch.setattr(da, "_login_reminder_state", lambda: state)

    def must_not_post(*a, **k):
        raise AssertionError("throttled reminder must not post")

    monkeypatch.setattr(da, "_post", must_not_post)
    assert da.send_login_reminder([]).startswith("throttled")


def test_login_reminder_unconfigured(monkeypatch, tmp_path):
    monkeypatch.delenv("DISCORD_MCX_BOT_TOKEN", raising=False)
    monkeypatch.delenv("DISCORD_MCX_PAPER_CHANNEL_ID", raising=False)
    monkeypatch.delenv("DISCORD_MCX_PICKS_CHANNEL_ID", raising=False)
    monkeypatch.setattr(da, "_login_reminder_state", lambda: tmp_path / ".none")
    assert da.send_login_reminder([]) == "unconfigured"
