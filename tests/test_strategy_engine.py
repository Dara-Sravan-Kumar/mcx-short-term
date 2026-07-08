"""Strategy fleet: param resolution/clamping, retirement + backfill,
wildcard cadence, capital weights, graduate flags. use_llm=False throughout
(no CLI calls); macro fetch is monkeypatched out."""
import json

import pytest

import config
from mcxbot import db, strategy_engine


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setattr(strategy_engine.macro_regime, "fetch_regime",
                        lambda warnings: {"dxy_regime": "SIDEWAYS", "vix": 15.0})
    c = db.connect(":memory:")
    db.ensure_paper_book(c)
    yield c
    c.close()


# ---------------------------------------------------------------------------
# resolve_params
# ---------------------------------------------------------------------------

def test_resolve_params_defaults():
    params = strategy_engine.resolve_params("TECHNICAL", None)
    assert params["rsi_entry_min"] == config.RSI_ENTRY_MIN
    assert params["min_reward_risk"] == config.MIN_REWARD_RISK
    assert params["_toggles"] == []


def test_resolve_params_clamps_to_bounds():
    raw = json.dumps({"rsi_entry_min": 5.0, "min_reward_risk": 99.0})
    params = strategy_engine.resolve_params("TECHNICAL", raw)
    lo, _ = config.STRATEGY_PARAM_BOUNDS["TECHNICAL"]["rsi_entry_min"]
    _, hi = config.STRATEGY_PARAM_BOUNDS["TECHNICAL"]["min_reward_risk"]
    assert params["rsi_entry_min"] == lo
    assert params["min_reward_risk"] == hi


def test_resolve_params_drops_unknown_keys_and_bad_toggles():
    raw = json.dumps({"nonsense": 1, "_toggles": ["require_volume_surge", "hack"]})
    params = strategy_engine.resolve_params("TECHNICAL", raw)
    assert "nonsense" not in params
    assert params["_toggles"] == ["require_volume_surge"]


def test_resolve_params_survives_malformed_json():
    params = strategy_engine.resolve_params("PULLBACK", "{not json")
    assert params["pullback_rsi_min"] == config.PULLBACK_RSI_MIN


# ---------------------------------------------------------------------------
# Fleet evolution
# ---------------------------------------------------------------------------

def _close_trades(conn, strategy: str, wins: int, losses: int, pnl_each=1000.0):
    """Insert closed paper positions to build a ledger for one variant."""
    for i in range(wins + losses):
        win = i < wins
        conn.execute(
            """INSERT INTO paper_positions
                 (strategy, commodity, direction, lots, multiplier, entry_date,
                  entry_ref_price, entry_fill_price, entry_charges, margin_blocked,
                  target_price, stop_price, status, exit_date, realized_pnl)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'CLOSED',?,?)""",
            (strategy, f"C{i}", "LONG", 1, 10.0, "2026-06-01", 100, 100, 10, 1000,
             110, 95, "2026-06-05", pnl_each if win else -pnl_each),
        )
    conn.commit()


def test_underperformer_retired_and_backfilled(conn):
    _close_trades(conn, "TECHNICAL_seed", wins=5, losses=25)   # 17% win rate
    ledger = strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0900",
                                                 {}, [], use_llm=False)
    retired = [e for e in ledger["events"] if e["type"] == "retired"]
    created = [e for e in ledger["events"] if e["type"] == "created"]
    assert any(e["variant_key"] == "TECHNICAL_seed" for e in retired)
    assert created and created[0]["parent"] == "TECHNICAL_seed"
    keys = {s["variant_key"] for s in db.get_active_strategies(conn, "TECHNICAL")}
    assert "TECHNICAL_seed" not in keys
    assert any(k.startswith("TECHNICAL_v") for k in keys)


def test_profitable_variant_not_retired(conn):
    _close_trades(conn, "TECHNICAL_seed", wins=20, losses=10)
    ledger = strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0900",
                                                 {}, [], use_llm=False)
    assert not any(e["type"] == "retired" and e["variant_key"] == "TECHNICAL_seed"
                   for e in ledger["events"])


def test_graduate_candidate_flagged(conn):
    _close_trades(conn, "PULLBACK_seed", wins=35, losses=20)   # 64% over 55
    ledger = strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0900",
                                                 {}, [], use_llm=False)
    grads = [e for e in ledger["events"] if e["type"] == "graduate_candidate"]
    assert any(e["variant_key"] == "PULLBACK_seed" for e in grads)


def test_wildcards_created_once_per_interval(conn):
    first = strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0900",
                                                {}, [], use_llm=False)
    wildcards = [e for e in first["events"] if e["type"] == "wildcard_created"]
    assert len(wildcards) == len(config.EVOLVING_CHANNELS)
    # same day again: cadence check must not spawn more
    second = strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0930",
                                                 {}, [], use_llm=False)
    assert not any(e["type"] == "wildcard_created" for e in second["events"])


def test_capital_weights_bounded_and_cover_all_strategies(conn):
    _close_trades(conn, "TECHNICAL_seed", wins=25, losses=5)   # strong PF
    ledger = strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0900",
                                                 {}, [], use_llm=False)
    weights = ledger["capital_weights"]
    active = [s["variant_key"] for rows in ledger["active_by_channel"].values()
              for s in rows]
    assert set(weights) == set(active)
    assert "NEWS" in weights
    for w in weights.values():
        assert 0 < w <= config.STRATEGY_MAX_CAPITAL_WEIGHT_PCT


def test_market_context_recorded(conn):
    strategy_engine.evaluate_and_evolve(conn, "2026-07-08", "0900",
                                        {"GOLD": {"score": 0.4}}, [], use_llm=False)
    row = db.get_latest_market_context(conn)
    assert row["dxy_regime"] == "SIDEWAYS"
    assert row["avg_commodity_sentiment"] == pytest.approx(0.4)
