"""Health/failure alerting: correct bucketing of news/LLM failures, no false
positives on benign warnings, throttle + unconfigured/no-failure short-circuits.
The Discord POST is monkeypatched so nothing leaves the process."""
import config
from mcxbot import discord_alerts


def test_detect_buckets_news_and_llm():
    warnings = [
        "GOLD: news fetch failed (timeout)",
        "global news fetch failed (503)",
        "Claude CLI ('claude') not found on PATH - neutral sentiment used",
        "discovery: WebSearch call failed - retrying WITHOUT web",
        "post-mortem: CLI exited 1 (something)",
        "Strategy proposal LLM call failed after 2 attempts",
        "Web dashboard render failed (x) - run unaffected",   # benign, ignored
        "Discord post failed: timeout",                        # benign, ignored
    ]
    found = discord_alerts.detect_failures(warnings)
    assert set(found) == {"News fetch", "LLM"}
    assert len(found["News fetch"]) == 2
    assert len(found["LLM"]) == 4


def test_no_failures_returns_early(monkeypatch, tmp_path):
    monkeypatch.setattr(discord_alerts, "_FAILURE_ALERT_STATE",
                        tmp_path / ".state")
    posted = {"n": 0}
    monkeypatch.setattr(discord_alerts, "_post",
                        lambda *a, **k: posted.__setitem__("n", posted["n"] + 1) or True)
    status = discord_alerts.send_failure_alerts("2026-07-16", "0900",
                                                ["all good", "picks: 3"])
    assert status == "no failures" and posted["n"] == 0


def test_sends_on_failure_and_throttles(monkeypatch, tmp_path):
    monkeypatch.setattr(discord_alerts, "_FAILURE_ALERT_STATE", tmp_path / ".state")
    monkeypatch.setattr(config, "discord_settings",
                        lambda: {"token": "t", "picks_channel": "c",
                                 "paper_channel": "", "strategy_channel": "",
                                 "macro_channel": "", "alerts_channel": ""})
    sent = []
    monkeypatch.setattr(discord_alerts, "_post",
                        lambda tok, ch, payload, w: sent.append(payload) or True)

    warns = ["GOLD: news fetch failed (x)", "discovery: CLI failed (y)"]
    assert discord_alerts.send_failure_alerts("2026-07-16", "0900", list(warns)) == "sent"
    assert len(sent) == 1
    title = sent[0]["embeds"][0]["title"]
    assert "health alert" in title.lower()
    # second call within the window is throttled (no new post)
    status2 = discord_alerts.send_failure_alerts("2026-07-16", "0900", list(warns))
    assert status2.startswith("throttled") and len(sent) == 1


def test_unconfigured_short_circuits(monkeypatch, tmp_path):
    monkeypatch.setattr(discord_alerts, "_FAILURE_ALERT_STATE", tmp_path / ".state")
    monkeypatch.setattr(config, "discord_settings",
                        lambda: {"token": "", "picks_channel": "", "paper_channel": "",
                                 "strategy_channel": "", "macro_channel": "",
                                 "alerts_channel": ""})
    status = discord_alerts.send_failure_alerts(
        "2026-07-16", "0900", ["GOLD: news fetch failed (x)"])
    assert status == "unconfigured"


def test_alerts_channel_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(discord_alerts, "_FAILURE_ALERT_STATE", tmp_path / ".state")
    monkeypatch.setattr(config, "discord_settings",
                        lambda: {"token": "t", "picks_channel": "PICKS",
                                 "paper_channel": "", "strategy_channel": "STRAT",
                                 "macro_channel": "", "alerts_channel": ""})
    used = {}
    monkeypatch.setattr(discord_alerts, "_post",
                        lambda tok, ch, payload, w: used.setdefault("ch", ch) or True)
    discord_alerts.send_failure_alerts("2026-07-16", "0900",
                                       ["discovery: CLI failed (y)"])
    assert used["ch"] == "STRAT"   # alerts unset -> strategy channel before picks
