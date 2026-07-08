"""Headline collection: per-commodity Google News RSS query sets + one shared
GLOBAL macro/geopolitics bucket, merged with yfinance .news for the futures
proxies where available.

Adapted from stockbot/news.py: the fetch/dedup/cutoff machinery is the same,
but instead of one company query per stock, each commodity runs a small SET
of queries (price outlook, supply drivers, inventories, India-specific) and
one extra GLOBAL sweep covers Fed/RBI, wars/sanctions/shipping, China demand,
DXY — the macro forces that move all commodities at once.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

import feedparser
import yfinance as yf

import config


def _from_yfinance(commodity: str) -> list[dict]:
    proxy = config.COMMODITIES[commodity]["proxy"]
    items = []
    try:
        news = yf.Ticker(proxy).news or []
    except Exception:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.NEWS_MAX_AGE_DAYS)
    for item in news:
        content = item.get("content", item)
        title = content.get("title")
        if not title:
            continue
        pub = content.get("pubDate") or content.get("providerPublishTime")
        when = None
        if isinstance(pub, str):
            try:
                when = datetime.fromisoformat(pub.replace("Z", "+00:00"))
            except ValueError:
                pass
        elif isinstance(pub, (int, float)):
            when = datetime.fromtimestamp(pub, tz=timezone.utc)
        if when is not None and when < cutoff:
            continue
        provider = content.get("provider") or {}
        items.append({
            "title": title.strip(),
            "publisher": (provider.get("displayName") if isinstance(provider, dict)
                          else content.get("publisher")) or "unknown",
            "date": when.strftime("%Y-%m-%d") if when else "",
        })
    return items


def _from_google_rss(query: str, max_items: int = 10) -> list[dict]:
    url = ("https://news.google.com/rss/search?q="
           + quote_plus(query)
           + "&hl=en-IN&gl=IN&ceid=IN:en")
    try:
        feed = feedparser.parse(url)
    except Exception:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=config.NEWS_MAX_AGE_DAYS)
    items = []
    for entry in feed.entries[:max_items]:
        title = getattr(entry, "title", "").strip()
        if not title:
            continue
        when = None
        if getattr(entry, "published_parsed", None):
            when = datetime.fromtimestamp(time.mktime(entry.published_parsed),
                                          tz=timezone.utc)
        if when is not None and when < cutoff:
            continue
        items.append({
            "title": title,
            "publisher": getattr(entry, "source", {}).get("title", "Google News")
                         if isinstance(getattr(entry, "source", None), dict)
                         else "Google News",
            "date": when.strftime("%Y-%m-%d") if when else "",
        })
    return items


def _dedup(items: list[dict], cap: int) -> list[dict]:
    """Dedup on normalized title, newest first (undated sort last)."""
    seen: set[str] = set()
    unique = []
    for h in items:
        key = "".join(ch for ch in h["title"].lower() if ch.isalnum())[:60]
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(h)
    unique.sort(key=lambda h: h["date"], reverse=True)
    return unique[:cap]


def fetch_commodity_headlines(commodity: str) -> list[dict]:
    """Up to MAX_HEADLINES_PER_COMMODITY recent headlines: every query in the
    commodity's set (MERGED, not fallback) + the proxy's yfinance .news."""
    items = _from_yfinance(commodity)
    for query in config.COMMODITY_NEWS_QUERIES.get(commodity, []):
        items += _from_google_rss(query, max_items=6)
    return _dedup(items, config.MAX_HEADLINES_PER_COMMODITY)


def fetch_global_headlines() -> list[dict]:
    """One shared macro/geopolitics sweep per run (Fed/RBI, wars, sanctions,
    shipping chokepoints, China demand, DXY, LME stocks, disasters)."""
    items: list[dict] = []
    for query in config.GLOBAL_NEWS_QUERIES:
        items += _from_google_rss(query, max_items=5)
    return _dedup(items, config.MAX_GLOBAL_HEADLINES)


def fetch_headlines_bulk(commodities: list[str], warnings: list[str],
                         max_workers: int = 8) -> tuple[dict[str, list[dict]], list[dict]]:
    """Fetch per-commodity + global headlines in parallel.

    Returns (headlines_by_commodity, global_headlines)."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    out: dict[str, list[dict]] = {}
    global_headlines: list[dict] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(fetch_commodity_headlines, c): c for c in commodities}
        global_future = pool.submit(fetch_global_headlines)
        for fut in as_completed(futures):
            c = futures[fut]
            try:
                out[c] = fut.result()
            except Exception as exc:
                warnings.append(f"{c}: news fetch failed ({exc})")
                out[c] = []
        try:
            global_headlines = global_future.result()
        except Exception as exc:
            warnings.append(f"global news fetch failed ({exc})")
    return out, global_headlines
