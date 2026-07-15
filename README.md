# MCXBot — MCX Commodity Short-Term Trading Suggestion Bot

Every-30-minutes bot that scans 9 MCX metals & energy commodities (GOLD,
SILVER, CRUDEOIL, NATURALGAS, COPPER, ALUMINIUM, ZINC, LEAD, NICKEL), suggests
short-term **LONG and SHORT** futures picks with entry/target/stop in MCX
contract terms, tracks every pick with mechanical exit rules, paper-trades a
₹5,00,000 virtual margin book with realistic futures economics, and reports
to a terminal dashboard + Discord. Architecture cloned from the proven
`stocks-short-term` NSE bot.

## Data: pluggable providers

- **v1 default (free, works today)** — international futures/ETC proxies via
  yfinance (COMEX gold/silver/copper/aluminium, NYMEX crude/natgas, LSE metal
  ETCs) converted to MCX-equivalent ₹ with USDINR and per-contract unit
  factors (`mcxbot/contracts.py`). Gold/silver carry an import-duty premium
  factor. Zinc/nickel ETCs are level-calibrated (percent moves faithful).
  LEAD has no working free proxy and is skipped until a broker is configured.
- **Fyers adapter (preferred: free data APIs, real MCX quotes)** — create an
  app at https://myapi.fyers.in, set `FYERS_APP_ID` / `FYERS_SECRET_ID` /
  `FYERS_PIN` in `.env`, then run `python fyers_login.py` once (browser
  login, paste auth code). The bot resolves near-month MCX futures from
  Fyers' symbol master and pulls daily candles with `cont_flag=1`
  (continuous history). Access tokens expire daily and are auto-refreshed
  each run via the refresh token; re-run `fyers_login.py` when the refresh
  token dies (~15 days — run warnings will say so). NOTE: Fyers once
  suspended MCX data for API users after MCX's platform migration — the
  first live run verifies it works; on failure the bot warns and falls back.
- **Dhan adapter (real MCX quotes; data APIs are a paid subscription)** —
  set `DHAN_CLIENT_ID` and `DHAN_ACCESS_TOKEN` in `.env`. Used when Fyers is
  not configured. Falls back to proxies (with a warning) on errors.

## Nine discovery channels × two directions

TECHNICAL (trend + RSI + MACD + pivot), NEWS (LLM catalyst, bidirectional),
PULLBACK (dip/rally to SMA20 inside a trend), ORDERFLOW (CMF proxy),
LIQUIDITY_SWEEP (stop hunt then reclaim/reject), FVG (fair-value-gap retest),
ANCHORED_VWAP (fresh reclaim/loss), VOLUME_PROFILE (POC support/resistance),
BREAKOUT_52W (52-week breakout/breakdown). Every gate mirrors for shorts
(RSI windows as 100−x from the same variant params). Targets climb the
daily+weekly pivot ladder; stops at swing extremes clamped to 3% adverse;
news sentiment vetoes trades it argues against (and *fuels* NEWS-channel
entries in either direction).

## News, macro events & sentiment

Per-commodity Google News query sets (OPEC, EIA inventories, central-bank
gold buying, mine strikes, import duty, LME stocks, monsoon...) plus one
GLOBAL bucket (Fed/RBI, wars/sanctions/shipping chokepoints, China demand,
DXY, disasters). One batched **Claude Code CLI** call per anchor slot
(09:00 / 17:00 / 21:00 IST — subscription-billed, no API key) scores each
commodity −1..+1 **and tags event types** (WAR, SANCTIONS, DISASTER,
CENTRAL_BANK, OPEC, INVENTORY, CHINA_DEMAND, CURRENCY, ETF_FLOWS,
DUTY_CHANGE, SUPPLY, DEMAND) into `commodity_events`. A macro-regime module
(DXY, US 10Y, S&P 500, USDINR, VIX) feeds the strategy ledger, the LLM
prompts, and the `require_macro_tailwind` / `require_event_catalyst` toggles.

## Self-evolving strategy fleet (the "reinforcement" loop)

Each channel runs a fleet of competing parameter variants judged on real
paper-trade outcomes: variants with <35% win rate after 30+ trades (or
stalled 120 days) are retired and their slot immediately backfilled by an
LLM-proposed replacement (clamped to per-channel bounds); a weekly wildcard
variant may combine gate toggles; capital weights follow profit factor
(5–40% of the book per strategy). Variants reaching **≥55% win rate over
50+ trades** are flagged `graduate_candidate` — the future **real-trading
allowlist**. Real order placement is HARD-DISABLED in v1
(`PLACE_ORDER_ENABLED = False`; `mcxbot/broker.py` blocks everything and,
even when enabled someday, only graduated variants may route).

## Paper trading (futures economics)

Single shared ₹5,00,000 book, positions in **lots with blocked margin**
(SPAN-approx % per commodity in `config.py`; GOLDM/SILVERM/CRUDEOILM minis
where available — full-size COPPER/NICKEL usually SKIP with the reason
shown). Sizing risks 1.5% of equity per trade, capped at 25% margin per
position and 60% total utilization, split across strategies by capital
weight. MCX cost model: ₹20 brokerage/order, **CTT 0.01% on sells**,
exchange/SEBI/stamp/GST, 0.03% slippage per side, tick-rounded fills.
Simplification: static margin, no daily MTM settlement; a gap through the
stop fills at the stop in paper but could be worse in reality.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # fill in Discord bot token + MCX channel IDs
```

Requires the [Claude Code CLI](https://claude.com/claude-code) on PATH for
sentiment + strategy proposals.

## Run

```powershell
.venv\Scripts\python.exe run_daily.py                # full run (market hours)
.venv\Scripts\python.exe run_daily.py --force        # run even when MCX is closed
.venv\Scripts\python.exe run_daily.py --no-llm       # skip Claude sentiment
.venv\Scripts\python.exe run_daily.py --no-discord   # skip Discord alerts
.venv\Scripts\python.exe run_daily.py --skip-news    # half-hourly cached-sentiment run
```

`run_mcxbot.ps1` is the Task Scheduler entrypoint. Register the tasks once
(the half-hourly scan starts at 09:15 so it never runs at the same moment as
an anchor run):

```powershell
$tr = 'powershell -ExecutionPolicy Bypass -File "C:\Users\srava\mcx-short-term\run_mcxbot.ps1"'
schtasks /Create /F /TN "MCXBot Anchor 0900" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:00 /TR $tr
schtasks /Create /F /TN "MCXBot Anchor 1700" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 17:00 /TR $tr
schtasks /Create /F /TN "MCXBot Anchor 2100" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 21:00 /TR $tr
schtasks /Create /F /TN "MCXBot Half-Hourly Scan" /SC WEEKLY /D MON,TUE,WED,THU,FRI `
  /ST 09:15 /RI 30 /DU 14:30 /TR ($tr + ' -SkipNews')
```

Web dashboard (read-only, live at http://localhost:8502 — port 8502 so it can
run alongside the StockBot dashboard on 8501): `run_dashboard.ps1` or
`.venv\Scripts\python.exe -m streamlit run dashboard_web.py --server.port 8502`.

A static snapshot dashboard is also rewritten to `data/dashboard.html` at the
end of every run (no server needed — just open the file in a browser, or
regenerate manually with `.venv\Scripts\python.exe -m mcxbot.web_dashboard`).

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tests -q
```

## Fyers login reminder — SHARED with stockbot (cross-repo contract)

When a run finds no fresh Fyers token, it posts an hourly-throttled Discord nudge
to log in (`discord_alerts.send_login_reminder`). **mcxbot and stockbot
(stocks-short-term) share one Fyers token** (`FYERS_TOKEN_PATH`, default
`C:/Users/srava/.fyers/fyers_token.json`), so they deliberately **share one
throttle file** next to that token: `<FYERS_TOKEN_PATH dir>/.fyers_login_reminder_sent`.
Whichever bot notices first pings; the other stays quiet for the hour — one stale
token yields **one** nudge, not two.

⚠️ **Do not change the throttle path/filename in only one repo.** Both mcxbot's
`mcxbot/discord_alerts._login_reminder_state()` and stockbot's equivalent must
resolve to the *same* file, or the shared throttle silently splits back into two.
`stocks-intraday` is **not** part of this — separate token/login
(`python -m bot.fyers_auth`) and its own throttle.

## Storage

SQLite at `data/mcxbot.db`: `picks` (direction-aware suggestions + exits),
`sentiment_log` (per anchor slot, with event tags), `commodity_events`,
`strategies` + `strategy_daily_context` (fleet + macro), `paper_book`,
`paper_positions`, `paper_trades` (immutable order ledger),
`paper_equity_log` (per-run equity curve), `tracking_log`, `run_log`.

> Suggestions + paper trading only — not financial advice, no real orders in v1.
