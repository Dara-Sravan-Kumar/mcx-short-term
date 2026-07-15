"""Central configuration for mcxbot.

Every tunable threshold lives here — logic modules must not hardcode values.
Architecture cloned from stocks-short-term's stockbot, adapted for MCX
commodity futures: long+short, lots/margin, macro-event news, 30-min cadence.
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "mcxbot.db"
DASHBOARD_HTML_PATH = DATA_DIR / "dashboard.html"   # rewritten after every run

# ---------------------------------------------------------------------------
# Universe — MCX metals + energy contract specs (single source of truth).
#
# trade_symbol   = the MCX contract the paper book trades (mini where sensible)
# quote_unit     = MCX quotation unit for that contract
# multiplier     = P&L in INR per lot per Rs 1 move in the quoted price
# tick           = minimum price increment (INR)
# margin_pct     = SPAN+exposure approximation (% of contract value blocked)
# proxy          = yfinance symbol used by the proxy data provider
# conv_mode      = FUTURES (real intl future: price x USDINR x unit_factor x premium)
#                  or ETC_CALIBRATED (LSE ETC tracks % moves; series rescaled so the
#                  latest bar equals ref_price_inr — levels approximate, moves faithful)
# unit_factor    = proxy quote unit -> MCX quote unit conversion (before USDINR)
# premium_factor = import duty / local premium fudge on top of landed conversion
#                  (gold & silver carry ~6% customs duty; verify periodically)
#
# NOTE: lot sizes / ticks / margins are config, not code — verify against
# MCX's contract-spec sheet (mcxindia.com) and adjust here when they change.
# COPPER and NICKEL have no mini contracts; their full-size margins usually
# exceed the per-position cap on a Rs 5L book, so picks alert but paper SKIPs.
# ---------------------------------------------------------------------------
TROY_OZ_G = 31.1035

COMMODITIES = {
    "GOLD": {
        "name": "Gold", "trade_symbol": "GOLDM", "quote_unit": "INR/10g",
        "lot_desc": "100 g", "multiplier": 10.0, "tick": 1.0, "margin_pct": 8.0,
        "proxy": "GC=F", "proxy_unit": "USD/ozt", "conv_mode": "FUTURES",
        "unit_factor": 10.0 / TROY_OZ_G, "premium_factor": 1.06,
    },
    "SILVER": {
        "name": "Silver", "trade_symbol": "SILVERM", "quote_unit": "INR/kg",
        "lot_desc": "5 kg", "multiplier": 5.0, "tick": 1.0, "margin_pct": 10.0,
        "proxy": "SI=F", "proxy_unit": "USD/ozt", "conv_mode": "FUTURES",
        "unit_factor": 1000.0 / TROY_OZ_G, "premium_factor": 1.06,
    },
    "CRUDEOIL": {
        "name": "Crude Oil", "trade_symbol": "CRUDEOILM", "quote_unit": "INR/bbl",
        "lot_desc": "10 bbl", "multiplier": 10.0, "tick": 1.0, "margin_pct": 18.0,
        "proxy": "CL=F", "proxy_unit": "USD/bbl", "conv_mode": "FUTURES",
        "unit_factor": 1.0, "premium_factor": 1.0,
    },
    "NATURALGAS": {
        "name": "Natural Gas", "trade_symbol": "NATGASMINI", "quote_unit": "INR/mmBtu",
        "lot_desc": "250 mmBtu", "multiplier": 250.0, "tick": 0.10, "margin_pct": 22.0,
        "proxy": "NG=F", "proxy_unit": "USD/mmBtu", "conv_mode": "FUTURES",
        "unit_factor": 1.0, "premium_factor": 1.0,
    },
    "COPPER": {
        "name": "Copper", "trade_symbol": "COPPER", "quote_unit": "INR/kg",
        "lot_desc": "2500 kg", "multiplier": 2500.0, "tick": 0.05, "margin_pct": 10.0,
        "proxy": "HG=F", "proxy_unit": "USD/lb", "conv_mode": "FUTURES",
        "unit_factor": 2.20462, "premium_factor": 1.0,
    },
    "ALUMINIUM": {
        "name": "Aluminium", "trade_symbol": "ALUMINI", "quote_unit": "INR/kg",
        "lot_desc": "1000 kg", "multiplier": 1000.0, "tick": 0.05, "margin_pct": 10.0,
        "proxy": "ALI=F", "proxy_unit": "USD/tonne", "conv_mode": "FUTURES",
        "unit_factor": 1.0 / 1000.0, "premium_factor": 1.0,
    },
    "ZINC": {
        "name": "Zinc", "trade_symbol": "ZINCMINI", "quote_unit": "INR/kg",
        "lot_desc": "1000 kg", "multiplier": 1000.0, "tick": 0.05, "margin_pct": 10.0,
        "proxy": "ZINC.L", "proxy_unit": "USD (ETC)", "conv_mode": "ETC_CALIBRATED",
        "unit_factor": 1.0, "premium_factor": 1.0, "ref_price_inr": 265.0,
    },
    "LEAD": {
        # NOTE: no working free proxy — the WisdomTree lead ETC (LEED.L) stopped
        # publishing data. Under the yfinance provider LEAD is skipped with a
        # warning each run; it becomes tradeable once Dhan creds are configured.
        "name": "Lead", "trade_symbol": "LEADMINI", "quote_unit": "INR/kg",
        "lot_desc": "1000 kg", "multiplier": 1000.0, "tick": 0.05, "margin_pct": 10.0,
        "proxy": "LEED.L", "proxy_unit": "USD (ETC)", "conv_mode": "ETC_CALIBRATED",
        "unit_factor": 1.0, "premium_factor": 1.0, "ref_price_inr": 185.0,
    },
    "NICKEL": {
        "name": "Nickel", "trade_symbol": "NICKEL", "quote_unit": "INR/kg",
        "lot_desc": "1500 kg", "multiplier": 1500.0, "tick": 0.50, "margin_pct": 12.0,
        "proxy": "NICK.L", "proxy_unit": "USD (ETC)", "conv_mode": "ETC_CALIBRATED",
        "unit_factor": 1.0, "premium_factor": 1.0, "ref_price_inr": 1350.0,
    },
}

WATCHLIST = list(COMMODITIES)      # keeps signals.py's loop shape from stockbot
USDINR_TICKER = "USDINR=X"

# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------
HISTORY_PERIOD = "1y"          # daily bars fetched per commodity
MIN_HISTORY_BARS = 60          # skip commodities with less history

# ---------------------------------------------------------------------------
# MCX session & run cadence (IST). Fresh news + LLM sentiment only on anchor
# slots; every other 30-min run reuses the latest anchor's cached sentiment
# (the --skip-news pattern from stockbot's hourly runs).
# ---------------------------------------------------------------------------
MARKET_OPEN = "09:00"
MARKET_CLOSE = "23:30"         # MCX non-agri close (23:55 in US-DST winter; keep conservative)
NEWS_ANCHOR_SLOTS = ("0900", "1700", "2100")   # IST: open / London-US overlap / US session

# ---------------------------------------------------------------------------
# Entry criteria (LONG side; SHORT mirrors as 100-x for RSI, sign-flips else)
# ---------------------------------------------------------------------------
RSI_ENTRY_MIN = 45.0
RSI_ENTRY_MAX = 68.0
MACD_CROSS_LOOKBACK = 3        # bullish/bearish crossover within N bars counts
MIN_MOVE_PCT = 1.0             # target must be >= 1% away (commodities move less than stocks)
MIN_REWARD_RISK = 1.5
MAX_RISK_PCT = 3.0             # stop clamped to at most 3% adverse (leverage!)
SENTIMENT_ENTRY_MIN = -0.2     # LONG blocked if sentiment <= this
SENTIMENT_SHORT_ENTRY_MAX = 0.2  # SHORT blocked if sentiment >= this
MAX_NEW_PICKS_PER_DAY = None   # None = uncapped; margin caps + capital weights limit

# ---------------------------------------------------------------------------
# News-first channel (Channel B): bidirectional — strong catalyst either way
# ---------------------------------------------------------------------------
NEWS_SENTIMENT_MIN = 0.5       # |score| >= this picks the direction
NEWS_CONFIDENCE_MIN = 0.5
NEWS_RSI_MAX = 75.0            # LONG: don't chase a vertical spike (SHORT mirror: RSI >= 25)
NEWS_MIN_REWARD_RISK = 1.2
MAX_NEWS_PICKS_PER_DAY = 4

# Ranking bonuses
VOL_RATIO_BONUS_THRESHOLD = 1.2
RSI_SWEETSPOT = (50.0, 65.0)
PIVOT_PROXIMITY_PCT = 1.0

# ---------------------------------------------------------------------------
# Exit criteria
# ---------------------------------------------------------------------------
SETUP_BROKEN_SMA_BARS = 2      # closes on wrong side of SMA20 for N consecutive bars
SETUP_BROKEN_RSI = 45.0        # LONG: RSI below this with MACD bear cross (SHORT: 100-x)
SENTIMENT_EXIT_MAX = -0.5      # LONG setup broken at/below this (SHORT: >= +0.5)
MAX_HOLDING_DAYS = 10          # trading days before EXPIRED

# ---------------------------------------------------------------------------
# Pullback channel (Channel C): dip to SMA20 inside a trend, both directions
# ---------------------------------------------------------------------------
PULLBACK_SMA20_TOUCH_PCT = 1.0
PULLBACK_MAX_CLOSE_BELOW_SMA20_PCT = 1.0
PULLBACK_RSI_MIN = 35.0
PULLBACK_RSI_MAX = 55.0
PULLBACK_MIN_MOM20 = 2.0                # 20d momentum proves trend (%) — commodities trend slower
PULLBACK_MAX_MOM5 = 0.0                 # 5d momentum <= 0 proves a dip (%)
PULLBACK_MIN_REWARD_RISK = 1.5
MAX_PULLBACK_PICKS_PER_DAY = None
PULLBACK_SETUP_BROKEN_SMA_BARS = 3

# ---------------------------------------------------------------------------
# Order Flow channel — Chaikin Money Flow daily-bar proxy
# ---------------------------------------------------------------------------
ORDERFLOW_CMF_MIN = 0.05
ORDERFLOW_MIN_REWARD_RISK = 1.5
MAX_ORDERFLOW_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# Liquidity Sweep channel — stop hunt then reclaim (both directions)
# ---------------------------------------------------------------------------
LIQSWEEP_MIN_REVERSAL_STRENGTH = 0.5
LIQSWEEP_MIN_REWARD_RISK = 1.5
MAX_LIQUIDITY_SWEEP_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# Fair Value Gap channel — 3-candle imbalance, entered on retest
# ---------------------------------------------------------------------------
FVG_LOOKBACK_BARS = 15
FVG_MIN_REWARD_RISK = 1.5
MAX_FVG_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# Anchored VWAP channel — anchored to swing low (long) / swing high (short)
# ---------------------------------------------------------------------------
AVWAP_LOOKBACK_BARS = 60
AVWAP_RECLAIM_TOLERANCE_PCT = 0.5
AVWAP_MIN_REWARD_RISK = 1.5
MAX_ANCHORED_VWAP_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# Volume Profile channel — pullback to the 60-bar POC proxy
# ---------------------------------------------------------------------------
VOLPROFILE_LOOKBACK_BARS = 60
VOLPROFILE_BINS = 20
VOLPROFILE_TOUCH_TOLERANCE_PCT = 1.0
VOLPROFILE_MIN_REWARD_RISK = 1.5
MAX_VOLUME_PROFILE_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# 52-Week Extreme channel — breakout above 252d high / breakdown below 252d low
# ---------------------------------------------------------------------------
BREAKOUT52W_TOLERANCE_PCT = 1.5
BREAKOUT52W_MIN_VOL_RATIO = 1.3
BREAKOUT52W_MIN_REWARD_RISK = 1.5
MAX_BREAKOUT_52W_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# EXPR channel — data-driven strategies discovered from the web / bred by the
# genetic mixer, evaluated as safe whitelist-only expressions (strategy_expr.py).
# ---------------------------------------------------------------------------
MAX_EXPR_PICKS_PER_DAY = None

# ---------------------------------------------------------------------------
# Macro regime (feeds strategy_daily_context, sentiment prompt, toggles)
# ---------------------------------------------------------------------------
GLOBAL_CRASH_THRESHOLD_PCT = -2.0   # S&P single-day return below this = crash cue
DXY_TICKER = "DX-Y.NYB"
US10Y_TICKER = "^TNX"
SP500_TICKER = "^GSPC"
VIX_TICKER = "^VIX"
VIX_LOW_MAX = 14.0
VIX_HIGH_MIN = 22.0

# ---------------------------------------------------------------------------
# News / sentiment. Per-commodity Google News RSS query sets + one GLOBAL
# macro/geopolitics bucket per run. Event taxonomy tagged by the LLM.
# ---------------------------------------------------------------------------
MAX_HEADLINES_PER_COMMODITY = 8
MAX_GLOBAL_HEADLINES = 12
NEWS_MAX_AGE_DAYS = 3
SENTIMENT_MODEL = "haiku"      # cheap on subscription quota; e.g. "sonnet"
CLAUDE_CLI_TIMEOUT = 300       # seconds per batched call

COMMODITY_NEWS_QUERIES = {
    "GOLD": ['gold price outlook', 'central bank gold buying',
             'gold ETF flows', 'gold import duty India', 'MCX gold'],
    "SILVER": ['silver price outlook', 'silver industrial demand solar',
               'MCX silver'],
    "CRUDEOIL": ['crude oil price', 'OPEC production quota',
                 'EIA crude inventory', 'oil sanctions tanker',
                 'Strait of Hormuz oil'],
    "NATURALGAS": ['natural gas price forecast', 'EIA natural gas storage',
                   'LNG exports hurricane Gulf'],
    "COPPER": ['copper price LME', 'China copper demand',
               'copper mine strike supply'],
    "ALUMINIUM": ['aluminium price LME', 'aluminium smelter China production'],
    "ZINC": ['zinc price LME', 'zinc mine supply smelter'],
    "LEAD": ['lead price LME', 'lead battery demand'],
    "NICKEL": ['nickel price LME', 'nickel Indonesia supply stainless EV'],
}
GLOBAL_NEWS_QUERIES = [
    'Federal Reserve interest rate decision',
    'RBI monetary policy rupee',
    'war geopolitical escalation sanctions',
    'shipping disruption Red Sea strait',
    'China PMI stimulus commodity demand',
    'OPEC+ meeting production decision',
    'dollar index DXY outlook',
    'LME inventory metals stocks',
    'commodity market disaster hurricane drought',
]

EVENT_TYPES = [
    "WAR", "SANCTIONS", "DISASTER", "CENTRAL_BANK", "OPEC", "INVENTORY",
    "CHINA_DEMAND", "CURRENCY", "ETF_FLOWS", "DUTY_CHANGE", "SUPPLY", "DEMAND",
]

# ---------------------------------------------------------------------------
# Paper trading — one shared virtual book, futures economics (lots + margin).
# Simplification (documented): margin is a static % of contract value blocked
# at entry and returned at exit with realized P&L; no daily MTM settlement.
# ---------------------------------------------------------------------------
PAPER_STARTING_CASH = 2_000_000.0  # INR, single shared cash pool (20 lakh)
PAPER_RISK_PCT_PER_TRADE = 1.5     # % of book equity risked entry->stop
PAPER_MAX_MARGIN_PCT_PER_POSITION = 25.0   # one position may block at most this % of equity
PAPER_MARGIN_UTILIZATION_CAP_PCT = 100.0   # total blocked margin cap, % of equity (test all strategies -> don't starve on cash)
PAPER_MIN_CASH_BUFFER = 500.0      # cash kept free for charges (INR)
# Prefer many small positions over a few big ones so the whole strategy fleet
# gets tested from one book: size each position toward this rupee margin ceiling
# but NEVER below 1 lot (whole-lot contracts like GOLD/COPPER cost more than this
# per lot and would otherwise never trade). None disables the soft cap.
PAPER_TARGET_MARGIN_PER_POSITION = 20_000.0
# Hard small-trade rule: no big trades. A position whose ONE lot would block
# more than this much margin is skipped entirely (no fractional lots exist), so
# every trade stays roughly in the 5k-20k band (ceiling set to 35k so the
# ALUMINIUM mini ~32.8k still trades; COPPER/NICKEL full contracts ~2L still
# skip). Exempt commodities (below) are the historical edge (precious metals)
# whose smallest mini lot unavoidably exceeds this — they are allowed exactly
# the lots the other caps permit. None disables.
PAPER_MAX_MARGIN_PER_POSITION = 35_000.0
PAPER_MARGIN_CEILING_EXEMPT = ("GOLD", "SILVER")

# MCX cost model per order (non-agri). All *_PCT are percent of turnover.
PAPER_SLIPPAGE_PCT = 0.03          # adverse fill assumption each side (futures are tight)
PAPER_BROKERAGE_PER_ORDER = 20.0   # flat INR per executed order (discount broker)
PAPER_CTT_PCT_SELL = 0.01          # commodities transaction tax, SELL side only
PAPER_EXCH_TXN_PCT = 0.0021        # MCX exchange transaction charge
PAPER_SEBI_PCT = 0.0001            # SEBI turnover fee
PAPER_STAMP_PCT_BUY = 0.002        # stamp duty, buy side only
PAPER_GST_PCT = 18.0               # on brokerage + exchange + SEBI

# ---------------------------------------------------------------------------
# Strategy engine — every channel is a fleet of competing parameter variants
# judged on paper-trade outcomes (mcxbot/strategy_engine.py). This is the
# "reinforcement" loop: retire losers, LLM proposes replacements, capital
# weights follow profit factor. graduate_candidate=1 variants are the future
# REAL-trading allowlist (PLACE_ORDER_ENABLED gate, hard False in v1).
# ---------------------------------------------------------------------------
STRATEGY_MIN_TRADES_FOR_RETIREMENT = 30
STRATEGY_STALLED_DAYS = 120
STRATEGY_RETIREMENT_WIN_RATE_FLOOR = 35.0
STRATEGY_GRADUATE_MIN_TRADES = 50
STRATEGY_GRADUATE_WIN_RATE = 55.0
STRATEGY_MIN_CAPITAL_WEIGHT_PCT = 5.0
STRATEGY_MAX_CAPITAL_WEIGHT_PCT = 25.0   # cap any single strategy's book share so the
                                         # large fleet stays broadly tested (was 40)
STRATEGY_WILDCARD_INTERVAL_DAYS = 3   # fill the fleet faster (was 7) for test-max mode
STRATEGY_FLEET_SIZE = 4
STRATEGY_FLEET_MAX = 6
STRATEGY_LLM_MODEL = "sonnet"

EVOLVING_CHANNELS = (
    "TECHNICAL", "PULLBACK", "ORDERFLOW", "LIQUIDITY_SWEEP",
    "FVG", "ANCHORED_VWAP", "VOLUME_PROFILE", "BREAKOUT_52W",
)

# ---------------------------------------------------------------------------
# Strategy discovery + synthesis pipeline (STRATEGY_DISCOVERY_SPEC.md).
# EXPR variants are PROPOSED by the web discoverer (Phase 3) + genetic mixer
# (Phase 4), must clear the out-of-sample backtest gate (Phase 2), then compete
# in the same self-evolving fleet as everything else. Discovery only proposes;
# paper trades are the real judge. Everything stays paper (PLACE_ORDER_ENABLED).
# ---------------------------------------------------------------------------
DISCOVERY_ENABLED = True
DISCOVERY_RUN_SLOT = "0900"          # only run the pipeline on this anchor slot
                                     # (morning: discovered strategies paper-test
                                     # same day; pairs with the daily Fyers login)
DISCOVERY_HORIZON_MIN_DAYS = 2       # reject faster-than-swing ideas
DISCOVERY_HORIZON_MAX_DAYS = MAX_HOLDING_DAYS   # reject longer-than-swing ideas
# Throttle: small universe + slow graduation -> cap how many NEW EXPR variants
# enter per day so the fleet is never flooded with un-provable candidates.
DISCOVERY_MAX_NEW_PER_DAY = 2        # from the web discoverer
MIXER_MAX_NEW_PER_DAY = 2            # from the genetic mixer
EXPR_FLEET_MAX = 12                  # hard ceiling on live EXPR variants at once

# Backtest gate (Phase 2) — the overfitting defense.
GATE_MIN_PROFIT_FACTOR = 1.2         # on held-out / validation data
GATE_MIN_TRADES = 12                 # need enough trades to trust the PF
GATE_VALIDATION_FRACTION = 0.35      # tail fraction held out of sample
GATE_MIN_REGIME_WINDOWS = 2          # PF must hold across >=N non-overlapping windows
GATE_REGIME_MIN_PROFIT_FACTOR = 1.0  # each window must at least not lose money
DISCOVERY_LLM_MODEL = "sonnet"       # translate web strategies -> EXPR specs

# --- Reflective post-mortem -------------------------------------------------
# A once/day LLM pass over recently CLOSED trades that diagnoses failure
# patterns and distills forward guidance (avoid / seek). The lessons are stored
# in trade_lessons and injected into BOTH the web-discovery prompt and the
# variant-proposal prompt the next morning, so generation is steered by what the
# book actually learned instead of searching/breeding blind. Best-effort: any
# failure just means no lessons that day; the trading run is never blocked.
POSTMORTEM_ENABLED = True
POSTMORTEM_RUN_SLOT = "2100"         # evening anchor: trades have settled, and
                                     # lessons are ready for the 09:00 discovery
POSTMORTEM_LLM_MODEL = "sonnet"      # diagnosis quality matters; subscription-billed
POSTMORTEM_MIN_CLOSED = 3            # skip if fewer than N closed picks to learn from
POSTMORTEM_LOOKBACK = 30             # analyze the most recent N closed picks
# Test-max mode (the 20L book easily funds it): grow each channel's fleet toward
# more competing parameter variants, capped at 6/channel -> up to 8*6 + NEWS = 49
# variants. At ~2 small positions each that is ~full-book utilization; the
# capital-weight floor auto-relaxes (min(5%, 100/N)) so no strategy is starved.
STRATEGY_FLEET_SIZE_BY_CHANNEL = {ch: 4 for ch in EVOLVING_CHANNELS}
STRATEGY_FLEET_MAX_BY_CHANNEL = {ch: 6 for ch in EVOLVING_CHANNELS}

# Guardrail bounds for LLM-proposed parameter variants (min, max) per channel.
# One param set governs both directions (RSI gates mirror as 100-x for shorts).
STRATEGY_PARAM_BOUNDS = {
    "TECHNICAL": {
        "rsi_entry_min": (30.0, 55.0),
        "rsi_entry_max": (55.0, 80.0),
        "min_reward_risk": (1.2, 3.0),
    },
    "PULLBACK": {
        "pullback_rsi_min": (25.0, 45.0),
        "pullback_rsi_max": (45.0, 65.0),
        "pullback_min_mom20": (1.0, 8.0),
        "pullback_max_mom5": (-3.0, 2.0),
        "pullback_min_reward_risk": (1.2, 3.0),
        "pullback_sma20_touch_pct": (0.5, 2.5),
    },
    "ORDERFLOW": {
        "cmf_min": (-0.05, 0.25),
        "min_reward_risk": (1.2, 3.0),
    },
    "LIQUIDITY_SWEEP": {
        "reversal_strength_min": (0.3, 0.8),
        "min_reward_risk": (1.2, 3.0),
    },
    "FVG": {
        "min_reward_risk": (1.2, 3.0),
    },
    "ANCHORED_VWAP": {
        "reclaim_tolerance_pct": (0.2, 2.0),
        "min_reward_risk": (1.2, 3.0),
    },
    "VOLUME_PROFILE": {
        "touch_tolerance_pct": (0.3, 3.0),
        "min_reward_risk": (1.2, 3.0),
    },
    "BREAKOUT_52W": {
        "tolerance_pct": (0.5, 4.0),
        "min_vol_ratio": (1.0, 2.5),
        "min_reward_risk": (1.2, 3.0),
    },
}

# Composable optional gate toggles the LLM can combine in a wildcard variant.
# Each key maps to a tested predicate in mcxbot/signals.py TOGGLE_CONDITIONS
# (all direction-aware).
STRATEGY_TOGGLE_LIBRARY = [
    "require_volume_surge",           # 20d avg volume ratio > VOL_RATIO_BONUS_THRESHOLD
    "require_order_flow_confirms",    # CMF sign matches trade direction
    "require_vwap_side",              # close on the trade's side of anchored VWAP
    "require_poc_side",               # close on the trade's side of the volume POC
    "require_near_52w_extreme",       # close near 252d high (long) / low (short)
    "require_macro_tailwind",         # DXY regime not fighting the trade (metals)
    "require_event_catalyst",         # same-slot commodity_event matching direction
]

# ---------------------------------------------------------------------------
# Broker (future real trading; HARD-DISABLED in v1)
# ---------------------------------------------------------------------------
PLACE_ORDER_ENABLED = False    # hard gate: real order placement is OFF in v1
DHAN_API_BASE = "https://api.dhan.co/v2"
DHAN_TIMEOUT = 20              # seconds per REST call


def dhan_settings() -> dict:
    """Read Dhan API credentials from the environment (after load_dotenv)."""
    return {
        "client_id": os.getenv("DHAN_CLIENT_ID", "").strip(),
        "access_token": os.getenv("DHAN_ACCESS_TOKEN", "").strip(),
    }


# ---------------------------------------------------------------------------
# Fyers API v3 (free market data incl. MCX; preferred provider when set up).
# Access tokens expire daily; refresh tokens last ~15 days — see fyers_login.py
# for the bootstrap and mcxbot/data_providers/fyers.py for the auto-refresh.
# ---------------------------------------------------------------------------
FYERS_API_BASE = "https://api-t1.fyers.in/api/v3"
FYERS_DATA_BASE = "https://api-t1.fyers.in/data"
FYERS_TIMEOUT = 20             # seconds per REST call
FYERS_HISTORY_DAYS = 360       # <= 366-day per-request limit on daily candles

# Sibling Fyers bots that share this same Fyers app but keep their OWN token
# file/format. The daily login (fyers_login.py) writes each one too, so ONE
# login covers all of them. Each: {path, format}. format "saved_at" writes
# {access_token, refresh_token, saved_at:<ISO>}; "issued" writes
# {access_token, refresh_token, issued:<YYYY-MM-DD>} (this bot's own format).
# Best-effort: a write failure warns but never blocks the login.
FYERS_EXTRA_TOKEN_TARGETS = [
    {"path": r"C:\Users\srava\stocks-intraday\data\cache\fyers_tokens.json",
     "format": "saved_at"},    # stocks-intraday uses bot/fyers_auth.py
]


def fyers_settings() -> dict:
    """Read Fyers API credentials from the environment (after load_dotenv)."""
    return {
        "app_id": os.getenv("FYERS_APP_ID", "").strip(),
        "secret_id": os.getenv("FYERS_SECRET_ID", "").strip(),
        "pin": os.getenv("FYERS_PIN", "").strip(),
        "redirect_uri": os.getenv(
            "FYERS_REDIRECT_URI",
            "https://trade.fyers.in/api-login/redirect-uri/index.html").strip(),
    }


# ---------------------------------------------------------------------------
# Discord (credentials come from .env / environment)
# ---------------------------------------------------------------------------
DISCORD_API_BASE = "https://discord.com/api/v10"


def discord_settings() -> dict:
    """Read Discord credentials from the environment (after load_dotenv)."""
    return {
        "token": os.getenv("DISCORD_MCX_BOT_TOKEN", "").strip(),
        "picks_channel": os.getenv("DISCORD_MCX_PICKS_CHANNEL_ID", "").strip(),
        "paper_channel": os.getenv("DISCORD_MCX_PAPER_CHANNEL_ID", "").strip(),
        "strategy_channel": os.getenv("DISCORD_MCX_STRATEGY_CHANNEL_ID", "").strip(),
        "macro_channel": os.getenv("DISCORD_MCX_MACRO_CHANNEL_ID", "").strip(),
        # Health/failure alerts (news fetch, LLM, login). Falls back to the
        # strategy channel, then picks, when unset.
        "alerts_channel": os.getenv("DISCORD_MCX_ALERTS_CHANNEL_ID", "").strip(),
    }
