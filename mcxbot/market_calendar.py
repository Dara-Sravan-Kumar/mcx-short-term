"""MCX session timing, anchor slots, and IST helpers.

MCX non-agri trades Mon-Fri 09:00-23:30 IST (23:55 during US winter time;
we keep the conservative close from config). Fresh news + LLM sentiment run
only at NEWS_ANCHOR_SLOTS; every other 30-min run reads the latest anchor's
cached sentiment.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import config

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist() -> str:
    return now_ist().strftime("%Y-%m-%d")


def _parse_hhmm(hhmm: str) -> time:
    return time(int(hhmm[:2]), int(hhmm[-2:]))


def is_market_hours(now: datetime | None = None) -> bool:
    """True Mon-Fri between MARKET_OPEN and MARKET_CLOSE IST."""
    now = now or now_ist()
    if now.weekday() >= 5:  # Sat/Sun
        return False
    open_t = _parse_hhmm(config.MARKET_OPEN.replace(":", ""))
    close_t = _parse_hhmm(config.MARKET_CLOSE.replace(":", ""))
    return open_t <= now.time() <= close_t


def run_slot_label(now: datetime | None = None) -> str:
    """HHMM label for this run, floored to the half hour (e.g. '0930', '2100').

    Used as the run_slot key in tracking/equity logs so each 30-min run gets
    its own row without colliding.
    """
    now = now or now_ist()
    minute = 30 if now.minute >= 30 else 0
    return f"{now.hour:02d}{minute:02d}"


def current_anchor_slot(now: datetime | None = None) -> tuple[str, str]:
    """(date, slot) of the most recent anchor at or before now.

    Before the day's first anchor (e.g. an 08:45 catch-up run), falls back to
    the PREVIOUS day's last anchor so cached sentiment from last night's US
    session is reused instead of triggering a fresh score at a non-anchor time.
    """
    now = now or now_ist()
    slots = sorted(config.NEWS_ANCHOR_SLOTS)
    todays = [s for s in slots if _parse_hhmm(s) <= now.time()]
    if todays:
        return now.strftime("%Y-%m-%d"), todays[-1]
    prev = now - timedelta(days=1)
    return prev.strftime("%Y-%m-%d"), slots[-1]


def sentiment_cache_key(now: datetime | None = None) -> str:
    """'YYYY-MM-DD:HHMM' anchor key under which sentiment is cached."""
    date, slot = current_anchor_slot(now)
    return f"{date}:{slot}"


def is_anchor_run(now: datetime | None = None) -> bool:
    """True when this run's half-hour slot IS an anchor slot (fresh news due)."""
    now = now or now_ist()
    return run_slot_label(now) in config.NEWS_ANCHOR_SLOTS
