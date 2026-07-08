"""News module: query coverage, dedup/cutoff machinery — no network
(RSS/yfinance fetchers are monkeypatched)."""
import config
from mcxbot import news


def test_every_commodity_has_a_query_set():
    for commodity in config.COMMODITIES:
        assert config.COMMODITY_NEWS_QUERIES.get(commodity), commodity


def test_global_queries_cover_the_macro_drivers():
    joined = " ".join(config.GLOBAL_NEWS_QUERIES).lower()
    for keyword in ("federal reserve", "rbi", "war", "china", "opec",
                    "dollar", "disaster"):
        assert keyword in joined, keyword


def test_dedup_removes_near_duplicate_titles_and_sorts_newest_first():
    items = [
        {"title": "Gold hits record high!", "publisher": "A", "date": "2026-07-07"},
        {"title": "GOLD HITS RECORD HIGH", "publisher": "B", "date": "2026-07-06"},
        {"title": "Fed holds rates", "publisher": "C", "date": "2026-07-08"},
        {"title": "", "publisher": "D", "date": "2026-07-08"},
    ]
    out = news._dedup(items, cap=10)
    assert [h["title"] for h in out] == ["Fed holds rates", "Gold hits record high!"]


def test_fetch_commodity_headlines_merges_sources(monkeypatch):
    monkeypatch.setattr(news, "_from_yfinance",
                        lambda c: [{"title": "Wire story on gold", "publisher": "Y",
                                    "date": "2026-07-08"}])
    monkeypatch.setattr(news, "_from_google_rss",
                        lambda q, max_items=10: [{"title": f"RSS: {q}",
                                                  "publisher": "G",
                                                  "date": "2026-07-07"}])
    out = news.fetch_commodity_headlines("GOLD")
    titles = [h["title"] for h in out]
    assert "Wire story on gold" in titles          # yfinance merged, not fallback
    assert any(t.startswith("RSS:") for t in titles)
    assert len(out) <= config.MAX_HEADLINES_PER_COMMODITY


def test_fetch_headlines_bulk_returns_both_buckets(monkeypatch):
    monkeypatch.setattr(news, "fetch_commodity_headlines",
                        lambda c: [{"title": f"{c} news", "publisher": "T", "date": ""}])
    monkeypatch.setattr(news, "fetch_global_headlines",
                        lambda: [{"title": "Global macro", "publisher": "T", "date": ""}])
    warnings = []
    by_commodity, global_hl = news.fetch_headlines_bulk(["GOLD", "COPPER"], warnings)
    assert set(by_commodity) == {"GOLD", "COPPER"}
    assert global_hl[0]["title"] == "Global macro"
    assert warnings == []
