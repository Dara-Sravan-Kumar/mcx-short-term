"""MCX session hours, run-slot labels, and anchor-slot cache keys."""
from datetime import datetime

from mcxbot.market_calendar import (
    IST, current_anchor_slot, is_anchor_run, is_market_hours, run_slot_label,
    sentiment_cache_key,
)


def _ist(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=IST)


def test_market_hours_weekday_open():
    assert is_market_hours(_ist(2026, 7, 8, 10, 0))       # Wed 10:00
    assert is_market_hours(_ist(2026, 7, 8, 23, 30))      # at close
    assert not is_market_hours(_ist(2026, 7, 8, 8, 59))   # before open
    assert not is_market_hours(_ist(2026, 7, 8, 23, 31))  # after close


def test_market_hours_weekend_closed():
    assert not is_market_hours(_ist(2026, 7, 11, 12, 0))  # Sat
    assert not is_market_hours(_ist(2026, 7, 12, 12, 0))  # Sun


def test_run_slot_label_floors_to_half_hour():
    assert run_slot_label(_ist(2026, 7, 8, 9, 0)) == "0900"
    assert run_slot_label(_ist(2026, 7, 8, 9, 29)) == "0900"
    assert run_slot_label(_ist(2026, 7, 8, 9, 30)) == "0930"
    assert run_slot_label(_ist(2026, 7, 8, 21, 59)) == "2130"


def test_anchor_slot_progression_through_the_day():
    assert current_anchor_slot(_ist(2026, 7, 8, 9, 0)) == ("2026-07-08", "0900")
    assert current_anchor_slot(_ist(2026, 7, 8, 16, 59)) == ("2026-07-08", "0900")
    assert current_anchor_slot(_ist(2026, 7, 8, 17, 0)) == ("2026-07-08", "1700")
    assert current_anchor_slot(_ist(2026, 7, 8, 22, 45)) == ("2026-07-08", "2100")


def test_anchor_before_first_slot_uses_previous_day_last_anchor():
    assert current_anchor_slot(_ist(2026, 7, 8, 8, 45)) == ("2026-07-07", "2100")
    assert sentiment_cache_key(_ist(2026, 7, 8, 8, 45)) == "2026-07-07:2100"


def test_is_anchor_run_only_on_anchor_half_hours():
    assert is_anchor_run(_ist(2026, 7, 8, 9, 5))       # 0900 slot
    assert is_anchor_run(_ist(2026, 7, 8, 17, 20))     # 1700 slot
    assert not is_anchor_run(_ist(2026, 7, 8, 9, 35))  # 0930 slot
    assert not is_anchor_run(_ist(2026, 7, 8, 18, 0))  # 1800 slot
