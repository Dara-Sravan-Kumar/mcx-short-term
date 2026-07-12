"""Static web dashboard: renders valid self-contained HTML from DB state,
handles an empty DB, escapes untrusted text, and writes where config says.
In-memory sqlite, no network."""
import pytest

import config
from mcxbot import db, web_dashboard


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.ensure_paper_book(c)
    yield c
    c.close()


def _insert_pick(c, **overrides):
    pick = {
        "commodity": "GOLD", "direction": "LONG", "trade_symbol": "GOLDM",
        "entry_date": "2026-07-10", "entry_price": 143000.0,
        "target_price": 145000.0, "stop_price": 141000.0,
        "pivot": 142900.0, "r1": 143500.0, "r2": 144000.0,
        "s1": 142000.0, "s2": 141500.0, "rsi_at_entry": 58.0,
        "macd_hist_at_entry": 12.0, "sentiment_at_entry": 0.3,
        "rationale": "unit test rationale", "channel": "TECHNICAL_seed",
    }
    pick.update(overrides)
    return db.insert_pick(c, pick)


def test_empty_db_renders_placeholders(conn):
    html = web_dashboard.render_html(conn)
    assert "<!doctype html>" in html
    assert "No open paper positions" in html
    assert "No active picks" in html
    assert "No runs logged yet" in html
    assert "Equity curve appears after a couple of runs" in html


def test_active_pick_and_last_run_shown(conn):
    _insert_pick(conn)
    db.log_run(conn, "2026-07-10", "1700", "t0", "t1", "FYERS", 9, 1, 0,
               ["GOLD: something odd"])
    html = web_dashboard.render_html(conn)
    assert "GOLD" in html
    assert "unit test rationale" in html
    assert "FYERS" in html
    assert "GOLD: something odd" in html          # warnings section


def test_closed_pick_pnl_direction_aware(conn):
    pid = _insert_pick(conn, direction="SHORT", entry_price=100.0)
    db.close_pick(conn, pid, "TARGET_HIT", "2026-07-11", 95.0, "target")
    html = web_dashboard.render_html(conn)
    assert "+5.00%" in html             # SHORT profit when price falls


def test_equity_curve_svg_present_after_two_rows(conn):
    for i, date in enumerate(("2026-07-09", "2026-07-10")):
        db.upsert_paper_equity(conn, date, "1700", cash=500000 + i * 1000,
                               margin_blocked=0.0, unrealized_pnl=0.0,
                               equity=500000 + i * 1000, realized_pnl_cum=0.0,
                               open_positions=0)
    html = web_dashboard.render_html(conn)
    assert "<svg" in html and "polyline" in html


def test_untrusted_text_is_escaped(conn):
    _insert_pick(conn, rationale='<script>alert("x")</script>')
    html = web_dashboard.render_html(conn)
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html


def test_write_uses_config_path(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_HTML_PATH", tmp_path / "dash.html")
    out = web_dashboard.write(conn)
    assert out == tmp_path / "dash.html"
    assert out.read_text(encoding="utf-8").startswith("<!doctype html>")
