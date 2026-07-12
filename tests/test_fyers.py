"""Fyers provider: factory selection, symbol-master resolution, candle
parsing and token refresh with mocked HTTP — no network calls."""
import json
from datetime import datetime, timedelta

import pytest

import config
from mcxbot import data_providers
from mcxbot.data_providers import fyers as fyers_mod
from mcxbot.data_providers.fyers import FyersProvider


CREDS = {"app_id": "AB01234-100", "secret_id": "SECRET", "pin": "1234",
         "redirect_uri": "https://example.com"}


def _master_row(root: str, expiry_days: int, code: str = "25AUG") -> list[str]:
    expiry = int((datetime.now() + timedelta(days=expiry_days)).timestamp())
    ticker = f"MCX:{root}{code}FUT"
    return [f"1120000{expiry_days}", f"{root} {code} FUT", "11", "10", "1.0",
            "", "0900-2330", "2026-07-08", str(expiry), ticker, "11", "20",
            "228120", root, "228120", "-1", "XX", "1120000"]


def _candles(n: int, base: float = 100000.0) -> list[list[float]]:
    start = datetime(2026, 1, 1)
    return [[int((start + timedelta(days=i)).timestamp()),
             base, base + 10, base - 10, base + 5, 1000] for i in range(n)]


# ------------------------------------------------------------------ factory
def test_factory_selects_fyers_when_configured(monkeypatch):
    monkeypatch.setenv("FYERS_APP_ID", "AB01234-100")
    monkeypatch.setenv("FYERS_SECRET_ID", "SECRET")
    monkeypatch.setenv("DHAN_CLIENT_ID", "client")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "token")
    provider = data_providers.get_provider([])
    assert provider.name == "FYERS"          # Fyers outranks Dhan (free data)


def test_factory_skips_fyers_without_secret(monkeypatch):
    monkeypatch.setenv("FYERS_APP_ID", "AB01234-100")
    monkeypatch.delenv("FYERS_SECRET_ID", raising=False)
    monkeypatch.delenv("DHAN_CLIENT_ID", raising=False)
    monkeypatch.delenv("DHAN_ACCESS_TOKEN", raising=False)
    provider = data_providers.get_provider([])
    assert provider.name == "YF_PROXY"


# ------------------------------------------------------------- symbol master
def test_resolves_nearest_valid_expiry(monkeypatch):
    rows = [
        _master_row("GOLDM", 3, "25JUL"),     # too close to expiry - skipped
        _master_row("GOLDM", 40, "25SEP"),
        _master_row("GOLDM", 12, "25AUG"),    # nearest valid -> chosen
        _master_row("GOLDGUINEA", 12),        # different root - no match
        _master_row("SILVERM", 20),
    ]
    provider = FyersProvider(CREDS)
    monkeypatch.setattr(provider, "_load_master", lambda w: rows)
    warnings = []
    resolved = provider._resolve_symbols(["GOLD", "SILVER", "COPPER"], warnings)
    assert resolved["GOLD"] == "MCX:GOLDM25AUGFUT"
    assert resolved["SILVER"] == "MCX:SILVERM25AUGFUT"
    assert "COPPER" not in resolved
    assert any("COPPER" in w for w in warnings)


def test_root_match_is_exact_not_prefix(monkeypatch):
    # COPPER's root must not match a hypothetical COPPERMINI listing
    rows = [_master_row("COPPERMINI", 20)]
    provider = FyersProvider(CREDS)
    monkeypatch.setattr(provider, "_load_master", lambda w: rows)
    assert provider._resolve_symbols(["COPPER"], []) == {}


def test_expiry_found_heuristically_when_columns_shift(monkeypatch):
    row = _master_row("GOLDM", 30)
    row.insert(0, "extra-leading-column")      # shift every index by one
    provider = FyersProvider(CREDS)
    monkeypatch.setattr(provider, "_load_master", lambda w: [row])
    resolved = provider._resolve_symbols(["GOLD"], [])
    assert resolved.get("GOLD") == "MCX:GOLDM25AUGFUT"


# ----------------------------------------------------------------- candles
class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def test_fetch_history_parses_candles(monkeypatch):
    provider = FyersProvider(CREDS)
    monkeypatch.setattr(provider, "_ensure_token", lambda w, force_refresh=False: "tok")
    monkeypatch.setattr(provider, "_resolve_symbols",
                        lambda c, w: {"GOLD": "MCX:GOLDM25AUGFUT"})
    seen = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        seen["params"] = params
        seen["headers"] = headers
        return _Resp({"s": "ok", "candles": _candles(80)})

    monkeypatch.setattr(fyers_mod.requests, "get", fake_get)
    warnings = []
    out = provider.fetch_history(["GOLD"], warnings)
    assert warnings == []
    assert len(out["GOLD"]) == 80
    assert list(out["GOLD"].columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert seen["params"]["cont_flag"] == "1"
    assert seen["params"]["resolution"] == "D"
    assert seen["headers"]["Authorization"] == "AB01234-100:tok"


def test_fetch_history_skips_short_history(monkeypatch):
    provider = FyersProvider(CREDS)
    monkeypatch.setattr(provider, "_ensure_token", lambda w, force_refresh=False: "tok")
    monkeypatch.setattr(provider, "_resolve_symbols",
                        lambda c, w: {"GOLD": "MCX:GOLDM25AUGFUT"})
    monkeypatch.setattr(fyers_mod.requests, "get",
                        lambda *a, **k: _Resp({"s": "ok", "candles": _candles(10)}))
    warnings = []
    out = provider.fetch_history(["GOLD"], warnings)
    assert out == {}
    assert any("only 10" in w for w in warnings)


def test_fetch_history_retries_once_on_401(monkeypatch):
    provider = FyersProvider(CREDS)
    tokens = iter(["stale", "fresh"])
    monkeypatch.setattr(provider, "_ensure_token",
                        lambda w, force_refresh=False: next(tokens))
    monkeypatch.setattr(provider, "_resolve_symbols",
                        lambda c, w: {"GOLD": "MCX:GOLDM25AUGFUT"})

    def fake_get(url, params=None, headers=None, timeout=None):
        if headers["Authorization"].endswith("stale"):
            return _Resp({"s": "error"}, status_code=401)
        return _Resp({"s": "ok", "candles": _candles(80)})

    monkeypatch.setattr(fyers_mod.requests, "get", fake_get)
    out = provider.fetch_history(["GOLD"], [])
    assert len(out["GOLD"]) == 80


def test_fetch_history_no_token_returns_empty(monkeypatch):
    provider = FyersProvider(CREDS)
    monkeypatch.setattr(fyers_mod, "load_token_cache", lambda: None)
    warnings = []
    assert provider.fetch_history(["GOLD"], warnings) == {}
    assert any("fyers_login.py" in w for w in warnings)


# -------------------------------------------------------------------- token
def test_stale_token_triggers_refresh(monkeypatch, tmp_path):
    cache_file = tmp_path / "fyers_token.json"
    cache_file.write_text(json.dumps({
        "access_token": "old", "refresh_token": "refresh",
        "issued": "2020-01-01"}), encoding="utf-8")
    monkeypatch.setattr(fyers_mod, "TOKEN_CACHE", cache_file)

    def fake_post(url, json=None, timeout=None):
        assert url.endswith("/validate-refresh-token")
        assert json["refresh_token"] == "refresh"
        assert json["pin"] == "1234"
        return _Resp({"s": "ok", "access_token": "new"})

    monkeypatch.setattr(fyers_mod.requests, "post", fake_post)
    provider = FyersProvider(CREDS)
    token = provider._ensure_token([])
    assert token == "new"
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert saved["access_token"] == "new"
    assert saved["issued"] == datetime.now().strftime("%Y-%m-%d")
    assert saved["refresh_token"] == "refresh"   # kept for next time


def test_fresh_token_used_without_refresh(monkeypatch, tmp_path):
    cache_file = tmp_path / "fyers_token.json"
    cache_file.write_text(json.dumps({
        "access_token": "current", "refresh_token": "refresh",
        "issued": datetime.now().strftime("%Y-%m-%d")}), encoding="utf-8")
    monkeypatch.setattr(fyers_mod, "TOKEN_CACHE", cache_file)
    monkeypatch.setattr(fyers_mod.requests, "post",
                        lambda *a, **k: pytest.fail("refresh must not be called"))
    assert FyersProvider(CREDS)._ensure_token([]) == "current"


def test_refresh_failure_warns_about_relogin(monkeypatch, tmp_path):
    cache_file = tmp_path / "fyers_token.json"
    cache_file.write_text(json.dumps({
        "access_token": "old", "refresh_token": "dead",
        "issued": "2020-01-01"}), encoding="utf-8")
    monkeypatch.setattr(fyers_mod, "TOKEN_CACHE", cache_file)
    monkeypatch.setattr(fyers_mod.requests, "post",
                        lambda *a, **k: _Resp({"s": "error",
                                               "message": "invalid refresh token"},
                                              status_code=401))
    warnings = []
    assert FyersProvider(CREDS)._ensure_token(warnings) is None
    assert any("fyers_login.py" in w for w in warnings)
