"""Paper futures book: margin blocking, lot sizing, MCX cost model
(CTT sell-side only), and rupee-exact round trips both directions.
In-memory sqlite, no network."""
import pytest

import config
from mcxbot import contracts, db, paper


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.ensure_paper_book(c)
    yield c
    c.close()


def _pick(commodity="CRUDEOIL", direction="LONG", entry=6000.0, target=6200.0,
          stop=5900.0, channel="TECHNICAL_seed"):
    spec = config.COMMODITIES[commodity]
    return {
        "id": 1, "commodity": commodity, "direction": direction,
        "trade_symbol": spec["trade_symbol"], "entry_price": entry,
        "target_price": target, "stop_price": stop, "channel": channel,
        "rationale": "unit test", "reward_risk": 2.0,
    }


# ---------------------------------------------------------------------------
# Cost model
# ---------------------------------------------------------------------------

def test_ctt_applies_to_sell_orders_only():
    spec = config.COMMODITIES["CRUDEOIL"]
    buy = paper.order_costs(2, 6000.0, spec, "BUY")
    sell = paper.order_costs(2, 6000.0, spec, "SELL")
    turnover = 6000.0 * 10 * 2
    assert buy.ctt == 0.0
    assert sell.ctt == pytest.approx(turnover * 0.0001)   # 0.01%
    assert buy.stamp > 0 and sell.stamp == 0.0            # stamp duty buy-side


def test_entry_fill_is_adverse_by_direction():
    spec = config.COMMODITIES["CRUDEOIL"]
    assert paper.entry_fill(6000.0, spec, "LONG") > 6000.0
    assert paper.entry_fill(6000.0, spec, "SHORT") < 6000.0
    assert paper.exit_fill(6000.0, spec, "LONG") < 6000.0
    assert paper.exit_fill(6000.0, spec, "SHORT") > 6000.0


# ---------------------------------------------------------------------------
# Sizing
# ---------------------------------------------------------------------------

def test_size_position_risk_binding(monkeypatch):
    # isolate the risk cap from the small-position target + small-trade ceiling caps
    monkeypatch.setattr(config, "PAPER_TARGET_MARGIN_PER_POSITION", None)
    monkeypatch.setattr(config, "PAPER_MAX_MARGIN_PER_POSITION", None)
    spec = config.COMMODITIES["CRUDEOIL"]
    # risk/lot = 100 * 10 = Rs 1000; 1.5% of 5L = 7500 -> 7 lots
    lots, note = paper.size_position(500_000, 500_000, 0.0, 6000.0, 5900.0,
                                     spec, "LONG")
    assert lots == 7
    assert "sized by risk" in note


def test_size_position_target_cap_keeps_positions_small():
    # default policy: size toward PAPER_TARGET_MARGIN_PER_POSITION, not the
    # 7 lots risk alone would allow. CRUDEOIL margin/lot ~10k -> 1 lot <= 20k.
    spec = config.COMMODITIES["CRUDEOIL"]
    lots, note = paper.size_position(500_000, 500_000, 0.0, 6000.0, 5900.0,
                                     spec, "LONG")
    assert lots == 1
    assert "sized by target size" in note


def test_size_position_target_cap_floors_at_one_lot():
    # a ZINC mini lot (~26.5k margin) costs more than the 20k target but still
    # sits under the 30k small-trade ceiling, so we take exactly 1 (never below
    # a lot) rather than silently excluding a tradeable contract.
    spec = config.COMMODITIES["ZINC"]
    margin_lot = contracts.margin_per_lot(265.0, spec)
    assert config.PAPER_TARGET_MARGIN_PER_POSITION < margin_lot \
        <= config.PAPER_MAX_MARGIN_PER_POSITION
    lots, _ = paper.size_position(2_000_000, 2_000_000, 0.0, 265.0, 260.0,
                                  spec, "LONG", commodity="ZINC")
    assert lots == 1


def test_size_position_skips_oversized_contract():
    # NICKEL (1500 kg lot, ~2.4L margin) is non-exempt: one lot busts the
    # small-trade ceiling, so the whole trade is skipped ("no big trades").
    spec = config.COMMODITIES["NICKEL"]
    lots, note = paper.size_position(2_000_000, 2_000_000, 0.0, 1350.0, 1330.0,
                                     spec, "LONG", commodity="NICKEL")
    assert lots == 0
    assert "ceiling" in note


def test_size_position_ceiling_caps_big_nonexempt():
    # CRUDEOIL fits under the ceiling, but risk alone would allow a big (50k+)
    # position; the small-trade ceiling holds it to <= 30k margin.
    spec = config.COMMODITIES["CRUDEOIL"]
    margin_lot = contracts.margin_per_lot(6000.0, spec)
    lots, _ = paper.size_position(2_000_000, 2_000_000, 0.0, 6000.0, 5990.0,
                                  spec, "LONG", commodity="CRUDEOIL")
    assert lots * margin_lot <= config.PAPER_MAX_MARGIN_PER_POSITION


def test_size_position_exempt_metal_allowed_over_ceiling():
    # GOLD's smallest mini lot (~57k margin) exceeds the 30k ceiling, but GOLD
    # is exempt (historical edge) so it still trades exactly one lot.
    spec = config.COMMODITIES["GOLD"]
    margin_lot = contracts.margin_per_lot(72_000.0, spec)
    assert margin_lot > config.PAPER_MAX_MARGIN_PER_POSITION   # would be skipped if not exempt
    lots, _ = paper.size_position(2_000_000, 2_000_000, 0.0, 72_000.0, 70_600.0,
                                  spec, "LONG", commodity="GOLD")
    assert lots == 1


def test_size_position_respects_utilization_cap():
    spec = config.COMMODITIES["CRUDEOIL"]
    # margin already at 99.9% of equity (100% cap) -> no room for another lot
    lots, note = paper.size_position(500_000, 500_000, 499_500, 6000.0, 5900.0,
                                     spec, "LONG")
    assert lots == 0


def test_size_position_strategy_budget_exhausted():
    spec = config.COMMODITIES["CRUDEOIL"]
    lots, note = paper.size_position(500_000, 500_000, 0.0, 6000.0, 5900.0,
                                     spec, "LONG", budget_cap=0.0)
    assert lots == 0
    assert "budget exhausted" in note


# ---------------------------------------------------------------------------
# Round trips balance to the rupee
# ---------------------------------------------------------------------------

def _round_trip(conn, direction, entry, exit_price, status="TARGET_HIT"):
    sign = 1 if direction == "LONG" else -1
    if status == "TARGET_HIT":
        target, stop = exit_price, entry - sign * 100   # tight, sizeable stop
    else:
        target, stop = entry + sign * 300, exit_price
    pick = _pick(direction=direction, entry=entry, target=target, stop=stop)
    opens = paper.open_positions_for_picks(conn, [pick], {}, "2026-07-08", "0900", [])
    assert opens[0]["action"] == "OPEN"
    closes = paper.close_positions_for_exits(
        conn,
        [{"commodity": pick["commodity"], "direction": direction, "status": status,
          "exit_price": exit_price, "exit_reason": "test"}],
        "2026-07-09", "0930", [])
    assert closes[0]["action"] == "CLOSE"
    return opens[0], closes[0]


def test_long_round_trip_cash_balances(conn):
    opened, closed = _round_trip(conn, "LONG", entry=6000.0, exit_price=6200.0)
    book = db.get_paper_book(conn)
    # final cash = starting + realized pnl (margin fully returned)
    assert book["cash"] == pytest.approx(
        config.PAPER_STARTING_CASH + closed["realized_pnl"], abs=0.05)
    assert closed["realized_pnl"] > 0


def test_short_round_trip_profits_when_price_falls(conn):
    opened, closed = _round_trip(conn, "SHORT", entry=6000.0, exit_price=5800.0)
    book = db.get_paper_book(conn)
    assert closed["realized_pnl"] > 0
    assert book["cash"] == pytest.approx(
        config.PAPER_STARTING_CASH + closed["realized_pnl"], abs=0.05)
    # gross pnl sanity: ~Rs 200 move x 10/lot x lots, minus charges
    spec = config.COMMODITIES["CRUDEOIL"]
    expected_gross = contracts.pnl(opened["fill_price"], closed["fill_price"],
                                   opened["lots"], spec, "SHORT")
    assert closed["realized_pnl"] == pytest.approx(
        expected_gross - opened["charges"] - closed["charges"], abs=0.05)


def test_short_round_trip_loses_when_price_rises(conn):
    _, closed = _round_trip(conn, "SHORT", entry=6000.0, exit_price=6150.0,
                            status="STOPPED_OUT")
    assert closed["realized_pnl"] < 0


def test_duplicate_open_position_is_rejected(conn):
    pick = _pick()
    paper.open_positions_for_picks(conn, [pick], {}, "2026-07-08", "0900", [])
    warnings = []
    actions = paper.open_positions_for_picks(conn, [pick], {}, "2026-07-08",
                                             "0930", warnings)
    assert not any(a["action"] == "OPEN" for a in actions)
    assert warnings   # second insert warned instead of double-opening
    assert len(db.get_open_paper_positions(conn)) == 1


def test_capital_weight_budget_caps_strategy(conn, monkeypatch):
    # isolate the strategy budget cap from the small-position target + ceiling caps
    monkeypatch.setattr(config, "PAPER_TARGET_MARGIN_PER_POSITION", None)
    monkeypatch.setattr(config, "PAPER_MAX_MARGIN_PER_POSITION", None)
    # 5% weight of 20L equity = Rs 100k margin budget; CRUDEOIL margin/lot ~10.8k
    pick = _pick()
    actions = paper.open_positions_for_picks(
        conn, [pick], {}, "2026-07-08", "0900", [],
        capital_weights={"TECHNICAL_seed": 5.0})
    assert actions[0]["action"] == "OPEN"
    assert actions[0]["lots"] == 9   # budget-bound, below what risk alone allows


def test_sentiment_at_entry_is_logged(conn):
    pick = _pick()
    pick["sentiment_at_entry"] = 0.42
    paper.open_positions_for_picks(conn, [pick], {}, "2026-07-08", "0900", [])
    pos = db.get_open_paper_position(conn, "CRUDEOIL", "TECHNICAL_seed")
    assert pos["sentiment_at_entry"] == pytest.approx(0.42)
    entry_trade = conn.execute(
        "SELECT sentiment_at_entry FROM paper_trades WHERE side='BUY'").fetchone()
    assert entry_trade["sentiment_at_entry"] == pytest.approx(0.42)


def test_mark_to_market_equity_identity(conn):
    pick = _pick()
    opened = paper.open_positions_for_picks(conn, [pick], {}, "2026-07-08",
                                            "0900", [])[0]
    book_state = paper.mark_to_market(conn, {}, "2026-07-08", "0900")
    # no snapshot -> ltp = entry fill -> unrealized 0; equity = cash + margin
    assert book_state["unrealized_pnl"] == pytest.approx(0.0)
    assert book_state["equity"] == pytest.approx(
        book_state["cash"] + book_state["margin_blocked"], abs=0.01)
    # entry charges are the only equity leak vs starting cash
    assert book_state["equity"] == pytest.approx(
        config.PAPER_STARTING_CASH - opened["charges"], abs=0.05)
