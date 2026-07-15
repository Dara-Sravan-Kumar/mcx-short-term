"""SQLite persistence layer — the only module that touches the database.

Ported from stockbot/db.py with futures deltas: picks/positions carry a
direction and trade in lots with blocked margin; sentiment rows tag macro
event types; strategy_daily_context stores the global macro regime (DXY,
US10Y, S&P, USDINR, VIX) instead of Nifty internals; equity/holdings/
fundamentals/universe tables are gone (no stock universe to manage).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS picks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  commodity TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'LONG',   -- LONG / SHORT
  trade_symbol TEXT,                        -- GOLDM, CRUDEOILM, ...
  entry_date TEXT NOT NULL,
  entry_price REAL NOT NULL,
  target_price REAL NOT NULL,
  stop_price REAL NOT NULL,
  pivot REAL, r1 REAL, r2 REAL, s1 REAL, s2 REAL,
  rsi_at_entry REAL, macd_hist_at_entry REAL,
  sentiment_at_entry REAL,
  rationale TEXT,
  channel TEXT NOT NULL DEFAULT 'TECHNICAL',
  status TEXT NOT NULL DEFAULT 'ACTIVE',
  exit_date TEXT, exit_price REAL, exit_reason TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
-- One active pick per (commodity, variant): each strategy variant trades a
-- commodity independently (incl. opposing directions). Migrated from the old
-- one-per-commodity index by dropping it and creating the composite v2.
DROP INDEX IF EXISTS uq_active_pick;
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_pick_v2
  ON picks(commodity, channel) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS sentiment_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  commodity TEXT NOT NULL,
  date TEXT NOT NULL,                -- anchor cache key: 'YYYY-MM-DD:HHMM'
  score REAL NOT NULL,
  confidence REAL,
  summary TEXT,
  event_tags TEXT,                   -- JSON [{type, direction, note}, ...]
  headline_count INTEGER,
  source TEXT NOT NULL,
  UNIQUE(commodity, date)
);

CREATE TABLE IF NOT EXISTS commodity_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  run_slot TEXT NOT NULL,            -- anchor slot the event was tagged in
  commodity TEXT NOT NULL,
  event_type TEXT NOT NULL,          -- WAR / DISASTER / CENTRAL_BANK / OPEC / ...
  direction_hint TEXT,               -- BULLISH / BEARISH / NEUTRAL
  confidence REAL,
  note TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS tracking_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  run_slot TEXT NOT NULL,            -- HHMM half-hour label
  kind TEXT NOT NULL,                -- PICK / PAPER
  commodity TEXT NOT NULL,
  channel TEXT,
  direction TEXT,
  price REAL,
  return_pct REAL,
  sentiment REAL,
  catalyst TEXT,
  note TEXT,
  UNIQUE(date, run_slot, kind, commodity)
);

CREATE TABLE IF NOT EXISTS run_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_date TEXT,
  run_slot TEXT,
  started_at TEXT,
  finished_at TEXT,
  provider TEXT,                     -- YF_PROXY / DHAN
  commodities_scanned INTEGER,
  new_picks INTEGER,
  exits INTEGER,
  warnings TEXT
);

CREATE TABLE IF NOT EXISTS paper_book (
  id INTEGER PRIMARY KEY CHECK (id = 1),   -- single shared book
  starting_cash REAL NOT NULL,
  cash REAL NOT NULL,
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS paper_positions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  strategy TEXT NOT NULL,            -- variant_key, e.g. TECHNICAL_v2 / NEWS
  commodity TEXT NOT NULL,
  trade_symbol TEXT,
  direction TEXT NOT NULL DEFAULT 'LONG',
  pick_id INTEGER REFERENCES picks(id),
  lots INTEGER NOT NULL,
  multiplier REAL NOT NULL,          -- INR P&L per lot per Rs 1 move
  lot_desc TEXT,
  entry_date TEXT NOT NULL,
  entry_ref_price REAL NOT NULL,     -- signal close the fill was derived from
  entry_fill_price REAL NOT NULL,    -- ref +/- slippage (adverse by direction)
  entry_charges REAL NOT NULL,
  margin_blocked REAL NOT NULL,      -- static SPAN-approx margin held at entry
  target_price REAL NOT NULL,
  stop_price REAL NOT NULL,
  sentiment_at_entry REAL,           -- macro/commodity sentiment score at open
  rationale TEXT,
  status TEXT NOT NULL DEFAULT 'OPEN',
  exit_date TEXT, exit_fill_price REAL, exit_charges REAL,
  realized_pnl REAL, exit_reason TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
-- One open paper position per (commodity, strategy variant); see uq_active_pick_v2.
DROP INDEX IF EXISTS uq_open_paper_pos;
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_paper_pos_v2
  ON paper_positions(commodity, strategy) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS paper_trades (   -- immutable ledger, one row per order
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  position_id INTEGER NOT NULL REFERENCES paper_positions(id),
  strategy TEXT NOT NULL,
  commodity TEXT NOT NULL,
  trade_symbol TEXT,
  direction TEXT NOT NULL,           -- position direction (LONG/SHORT)
  side TEXT NOT NULL,                -- order side: BUY / SELL
  trade_date TEXT NOT NULL,
  run_slot TEXT NOT NULL,
  lots INTEGER NOT NULL,
  multiplier REAL NOT NULL,
  ref_price REAL NOT NULL,
  fill_price REAL NOT NULL,
  turnover REAL NOT NULL,            -- fill * multiplier * lots
  brokerage REAL, ctt REAL, exch_txn REAL, sebi REAL, stamp REAL, gst REAL,
  total_charges REAL NOT NULL,
  cash_delta REAL NOT NULL,          -- entry: -(margin+charges); exit: +(margin+pnl-charges)
  cash_after REAL NOT NULL,
  sentiment_at_entry REAL,           -- position sentiment at open (copied to both orders)
  reason TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS paper_equity_log (   -- per-run equity curve
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  run_slot TEXT NOT NULL,
  cash REAL,
  margin_blocked REAL,
  unrealized_pnl REAL,
  equity REAL,
  realized_pnl_cum REAL,
  open_positions INTEGER,
  UNIQUE(date, run_slot)
);

CREATE TABLE IF NOT EXISTS strategies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  channel TEXT NOT NULL,
  variant_key TEXT NOT NULL UNIQUE,
  params_json TEXT,                         -- JSON overrides; NULL = channel defaults
  status TEXT NOT NULL DEFAULT 'ACTIVE',    -- ACTIVE / RETIRED
  graduate_candidate INTEGER NOT NULL DEFAULT 0,  -- future real-trading allowlist
  retirable INTEGER NOT NULL DEFAULT 1,     -- NEWS = 0, permanent
  origin TEXT NOT NULL DEFAULT 'seed',
  parent_variant_key TEXT,
  generation_rationale TEXT,
  created_at TEXT DEFAULT (datetime('now')),
  retired_at TEXT,
  retired_reason TEXT
);

-- Phase 3/4 discovery + synthesis audit log (one row per candidate outcome).
CREATE TABLE IF NOT EXISTS discovery_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  kind TEXT NOT NULL,                 -- REGISTERED / REJECTED / FLAGGED
  origin TEXT,                        -- web:top / web:latest / mixer:crossover / ...
  name TEXT,
  direction TEXT,
  entry_expr TEXT,
  needs_indicator TEXT,              -- set for FLAGGED (needs indicator we lack)
  gate_passed INTEGER,
  gate_reason TEXT,
  gate_trades INTEGER,
  gate_oos_pf REAL,
  variant_key TEXT,                  -- set when REGISTERED
  source_url TEXT,
  rationale TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);

-- Reflective post-mortem output (one row per day). The LLM's diagnosis of the
-- day's closed trades: a plain-language summary plus JSON arrays of failure
-- patterns and forward guidance (avoid / seek) that steer discovery + proposals.
CREATE TABLE IF NOT EXISTS trade_lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL UNIQUE,
  trades_analyzed INTEGER,
  losers INTEGER,
  summary TEXT,                       -- one-paragraph diagnosis
  failure_patterns TEXT,              -- JSON [{pattern, evidence}, ...]
  avoid TEXT,                         -- JSON [str, ...] setups/conditions to steer away from
  seek TEXT,                          -- JSON [str, ...] setups/conditions to steer toward
  model TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS strategy_daily_context (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  run_slot TEXT NOT NULL,
  dxy_close REAL,
  dxy_return_pct REAL,
  dxy_regime TEXT,            -- UPTREND / DOWNTREND / SIDEWAYS
  us10y_yield REAL,
  us10y_change REAL,
  sp500_return_pct REAL,
  usdinr REAL,
  usdinr_return_pct REAL,
  vix REAL,
  vix_regime TEXT,            -- LOW / NORMAL / HIGH
  risk_off INTEGER,           -- 0/1: VIX HIGH and S&P down
  global_crash INTEGER,       -- 0/1: S&P <= GLOBAL_CRASH_THRESHOLD_PCT
  avg_commodity_sentiment REAL,
  UNIQUE(date, run_slot)
);

-- Backtest results (walk-forward engine, mcxbot/backtest.py). Independent of
-- the live paper book: each run is a self-contained snapshot of historical
-- edge, kept so the dashboard's Backtest mode can render the latest (or any
-- prior) run without recomputing.
CREATE TABLE IF NOT EXISTS backtest_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT DEFAULT (datetime('now')),
  provider TEXT,
  data_from TEXT,
  data_to TEXT,
  bars INTEGER,
  commodities INTEGER,
  cost_pct REAL,
  risk_frac REAL,
  note TEXT
);

CREATE TABLE IF NOT EXISTS backtest_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES backtest_runs(id),
  channel TEXT NOT NULL,
  commodity TEXT NOT NULL,
  direction TEXT NOT NULL,
  entry_date TEXT, entry_price REAL,
  exit_date TEXT, exit_price REAL,
  status TEXT,
  bars_held INTEGER,
  risk_pct REAL,
  gross_pnl_pct REAL,
  pnl_pct REAL,
  r_multiple REAL
);
CREATE INDEX IF NOT EXISTS ix_backtest_trades_run ON backtest_trades(run_id);

CREATE TABLE IF NOT EXISTS backtest_stats (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES backtest_runs(id),
  scope TEXT NOT NULL,               -- CHANNEL / COMMODITY / OVERALL
  name TEXT NOT NULL,                -- channel/commodity name, or 'ALL'
  trades INTEGER, wins INTEGER, losses INTEGER,
  win_rate REAL, avg_win REAL, avg_loss REAL, profit_factor REAL,
  expectancy_pct REAL, total_return_pct REAL, avg_r REAL, total_r REAL,
  max_drawdown_pct REAL, avg_bars_held REAL,
  long_trades INTEGER, short_trades INTEGER, compounded_return_pct REAL
);
CREATE INDEX IF NOT EXISTS ix_backtest_stats_run ON backtest_stats(run_id);
"""

# NEWS keeps a permanent, non-retirable row so capital weighting spans every
# live strategy uniformly (same rationale as stockbot).
SEED_STRATEGIES = [(ch, f"{ch}_seed", 1) for ch in config.EVOLVING_CHANNELS] + [
    ("NEWS", "NEWS", 0),
]


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else config.DB_PATH
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate(conn)
    _seed(conn)
    return conn


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str,
                           decl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive column migrations for databases created before a column existed
    (CREATE TABLE IF NOT EXISTS never alters an existing table)."""
    _add_column_if_missing(conn, "paper_positions", "sentiment_at_entry", "REAL")
    _add_column_if_missing(conn, "paper_trades", "sentiment_at_entry", "REAL")
    # per-position mark, refreshed each real-MCX run so a read-only dashboard can
    # show current price / current unrealized P&L without recomputing live.
    _add_column_if_missing(conn, "paper_positions", "last_ltp", "REAL")
    _add_column_if_missing(conn, "paper_positions", "last_unrealized", "REAL")
    _add_column_if_missing(conn, "paper_positions", "last_marked_at", "TEXT")
    # Running max adverse / max favorable excursion per pick, updated each run so
    # the post-mortem can see how far a trade went for/against before it closed
    # (diagnoses stops-too-tight / targets-too-far / exits-too-late).
    _add_column_if_missing(conn, "picks", "mae_price", "REAL")
    _add_column_if_missing(conn, "picks", "mfe_price", "REAL")
    # Structured indicator-field guidance from the post-mortem (subset of the
    # strategy vocabulary), consumed directly by the genetic mixer.
    _add_column_if_missing(conn, "trade_lessons", "avoid_fields", "TEXT")
    _add_column_if_missing(conn, "trade_lessons", "seek_fields", "TEXT")
    conn.commit()


def _seed(conn: sqlite3.Connection) -> None:
    """Per-channel strategy seeding (adding a channel later seeds only the
    missing ones) + one-time paper book top-up when PAPER_STARTING_CASH grows."""
    existing = {r["channel"] for r in conn.execute("SELECT DISTINCT channel FROM strategies")}
    missing = [(ch, key, retirable) for ch, key, retirable in SEED_STRATEGIES
               if ch not in existing]
    if missing:
        conn.executemany(
            "INSERT INTO strategies (channel, variant_key, params_json, retirable, origin) "
            "VALUES (?,?,NULL,?,'seed')",
            missing,
        )
        conn.commit()

    book = conn.execute("SELECT starting_cash FROM paper_book WHERE id = 1").fetchone()
    if book is not None and book["starting_cash"] < config.PAPER_STARTING_CASH:
        delta = config.PAPER_STARTING_CASH - book["starting_cash"]
        conn.execute(
            "UPDATE paper_book SET starting_cash = ?, cash = cash + ?, "
            "updated_at = datetime('now') WHERE id = 1",
            (config.PAPER_STARTING_CASH, delta),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Picks
# ---------------------------------------------------------------------------

def get_active_picks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM picks WHERE status = 'ACTIVE' ORDER BY entry_date"
    ).fetchall()


def insert_pick(conn: sqlite3.Connection, pick: dict) -> int | None:
    """Insert a new ACTIVE pick. Returns its id, or None if this variant
    already holds an active pick on the commodity (one per commodity+channel;
    different variants trade the same commodity independently)."""
    cols = (
        "commodity direction trade_symbol entry_date entry_price target_price "
        "stop_price pivot r1 r2 s1 s2 rsi_at_entry macd_hist_at_entry "
        "sentiment_at_entry rationale channel"
    ).split()
    try:
        cur = conn.execute(
            f"INSERT INTO picks ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [pick.get(c) for c in cols],
        )
        conn.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None


def update_pick_excursion(conn: sqlite3.Connection, pick_id: int,
                          mae_price: float, mfe_price: float) -> None:
    """Persist a pick's running worst (mae) and best (mfe) price seen so far."""
    conn.execute(
        "UPDATE picks SET mae_price=?, mfe_price=? WHERE id=?",
        (round(float(mae_price), 2), round(float(mfe_price), 2), pick_id))
    conn.commit()


def close_pick(conn: sqlite3.Connection, pick_id: int, status: str,
               exit_date: str, exit_price: float, exit_reason: str) -> None:
    conn.execute(
        "UPDATE picks SET status=?, exit_date=?, exit_price=?, exit_reason=? WHERE id=?",
        (status, exit_date, exit_price, exit_reason, pick_id),
    )
    conn.commit()


def get_closed_picks_stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        """SELECT status, direction, exit_price, entry_price FROM picks
           WHERE status != 'ACTIVE' AND exit_price IS NOT NULL"""
    ).fetchall()
    if not rows:
        return {"closed": 0, "wins": 0, "win_rate": 0.0, "avg_win": 0.0, "avg_loss": 0.0}
    pnls = []
    for r in rows:
        sign = 1 if r["direction"] == "LONG" else -1
        pnls.append(sign * (r["exit_price"] - r["entry_price"]) / r["entry_price"] * 100)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    return {
        "closed": len(pnls),
        "wins": len(wins),
        "win_rate": len(wins) / len(pnls) * 100,
        "avg_win": sum(wins) / len(wins) if wins else 0.0,
        "avg_loss": sum(losses) / len(losses) if losses else 0.0,
    }


def get_recent_closed_picks(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM picks WHERE status != 'ACTIVE' ORDER BY exit_date DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()


# ---------------------------------------------------------------------------
# Sentiment cache (keyed by anchor slot 'YYYY-MM-DD:HHMM') + event tags
# ---------------------------------------------------------------------------

def get_sentiment(conn: sqlite3.Connection, commodity: str, date: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sentiment_log WHERE commodity=? AND date=?", (commodity, date)
    ).fetchone()


def upsert_sentiment(conn: sqlite3.Connection, commodity: str, date: str, score: float,
                     confidence: float, summary: str, event_tags: str | None,
                     headline_count: int, source: str) -> None:
    conn.execute(
        """INSERT INTO sentiment_log
             (commodity, date, score, confidence, summary, event_tags, headline_count, source)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(commodity, date) DO UPDATE SET
             score=excluded.score, confidence=excluded.confidence, summary=excluded.summary,
             event_tags=excluded.event_tags, headline_count=excluded.headline_count,
             source=excluded.source""",
        (commodity, date, score, confidence, summary, event_tags, headline_count, source),
    )
    conn.commit()


def insert_commodity_event(conn: sqlite3.Connection, date: str, run_slot: str,
                           commodity: str, event_type: str, direction_hint: str | None,
                           confidence: float | None, note: str | None) -> None:
    conn.execute(
        """INSERT INTO commodity_events
             (date, run_slot, commodity, event_type, direction_hint, confidence, note)
           VALUES (?,?,?,?,?,?,?)""",
        (date, run_slot, commodity, event_type, direction_hint, confidence, note),
    )
    conn.commit()


def clear_commodity_events(conn: sqlite3.Connection, date: str, run_slot: str,
                           commodity: str) -> None:
    """Re-scoring the same anchor slot replaces its events instead of duplicating."""
    conn.execute(
        "DELETE FROM commodity_events WHERE date=? AND run_slot=? AND commodity=?",
        (date, run_slot, commodity),
    )
    conn.commit()


def get_events_for_slot(conn: sqlite3.Connection, date: str,
                        run_slot: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM commodity_events WHERE date=? AND run_slot=? ORDER BY commodity",
        (date, run_slot),
    ).fetchall()


def get_recent_events(conn: sqlite3.Connection, limit: int = 30) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM commodity_events ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


# ---------------------------------------------------------------------------
# Tracking history + run log
# ---------------------------------------------------------------------------

def upsert_tracking(conn: sqlite3.Connection, date: str, run_slot: str, kind: str,
                    commodity: str, channel: str | None, direction: str | None,
                    price, return_pct, sentiment, catalyst: str | None,
                    note: str | None) -> None:
    conn.execute(
        """INSERT INTO tracking_log
             (date, run_slot, kind, commodity, channel, direction, price,
              return_pct, sentiment, catalyst, note)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(date, run_slot, kind, commodity) DO UPDATE SET
             channel=excluded.channel, direction=excluded.direction,
             price=excluded.price, return_pct=excluded.return_pct,
             sentiment=excluded.sentiment, catalyst=excluded.catalyst,
             note=excluded.note""",
        (date, run_slot, kind, commodity, channel, direction, price, return_pct,
         sentiment, catalyst, note),
    )
    conn.commit()


def log_run(conn: sqlite3.Connection, run_date: str, run_slot: str, started_at: str,
            finished_at: str, provider: str, commodities_scanned: int,
            new_picks: int, exits: int, warnings: list[str]) -> None:
    conn.execute(
        """INSERT INTO run_log (run_date, run_slot, started_at, finished_at, provider,
                                commodities_scanned, new_picks, exits, warnings)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (run_date, run_slot, started_at, finished_at, provider, commodities_scanned,
         new_picks, exits, "; ".join(warnings) if warnings else None),
    )
    conn.commit()


def get_last_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM run_log ORDER BY id DESC LIMIT 1").fetchone()


# ---------------------------------------------------------------------------
# Paper trading book (futures: lots + blocked margin)
# ---------------------------------------------------------------------------

def ensure_paper_book(conn: sqlite3.Connection) -> bool:
    """Seed the shared paper book once. Returns True if created."""
    if conn.execute("SELECT COUNT(*) FROM paper_book").fetchone()[0] > 0:
        return False
    conn.execute(
        "INSERT INTO paper_book (id, starting_cash, cash) VALUES (1, ?, ?)",
        (config.PAPER_STARTING_CASH, config.PAPER_STARTING_CASH),
    )
    conn.commit()
    return True


def get_paper_book(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM paper_book WHERE id = 1").fetchone()


def get_open_paper_positions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM paper_positions WHERE status = 'OPEN' ORDER BY entry_date, commodity"
    ).fetchall()


def update_position_mark(conn: sqlite3.Connection, position_id: int, ltp: float,
                         unrealized: float, marked_at: str) -> None:
    """Persist the latest mark for one open position (real-MCX runs only)."""
    conn.execute(
        "UPDATE paper_positions SET last_ltp = ?, last_unrealized = ?, "
        "last_marked_at = ? WHERE id = ?",
        (round(ltp, 2), round(unrealized, 2), marked_at, position_id))


def get_open_paper_position(conn: sqlite3.Connection, commodity: str,
                            strategy: str | None = None) -> sqlite3.Row | None:
    """Open position for a commodity. With multiple variants trading the same
    commodity, pass `strategy` to select the right one; without it returns the
    first open position (legacy callers / single-position commodities)."""
    if strategy is not None:
        return conn.execute(
            "SELECT * FROM paper_positions WHERE status = 'OPEN' "
            "AND commodity = ? AND strategy = ?",
            (commodity, strategy),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM paper_positions WHERE status = 'OPEN' AND commodity = ?",
        (commodity,),
    ).fetchone()


_POSITION_COLS = (
    "strategy commodity trade_symbol direction pick_id lots multiplier lot_desc "
    "entry_date entry_ref_price entry_fill_price entry_charges margin_blocked "
    "target_price stop_price sentiment_at_entry rationale"
).split()

_TRADE_COLS = (
    "position_id strategy commodity trade_symbol direction side trade_date run_slot "
    "lots multiplier ref_price fill_price turnover brokerage ctt exch_txn sebi "
    "stamp gst total_charges cash_delta cash_after sentiment_at_entry reason"
).split()


def open_paper_position(conn: sqlite3.Connection, pos: dict, trade: dict) -> int | None:
    """Insert position + entry-order ledger row + cash debit atomically.

    Returns the new position id, or None if the commodity already has an
    OPEN paper position."""
    try:
        cur = conn.execute(
            f"INSERT INTO paper_positions ({','.join(_POSITION_COLS)}) "
            f"VALUES ({','.join('?' * len(_POSITION_COLS))})",
            [pos.get(c) for c in _POSITION_COLS],
        )
        position_id = cur.lastrowid
        trade = dict(trade, position_id=position_id)
        conn.execute(
            f"INSERT INTO paper_trades ({','.join(_TRADE_COLS)}) "
            f"VALUES ({','.join('?' * len(_TRADE_COLS))})",
            [trade.get(c) for c in _TRADE_COLS],
        )
        conn.execute(
            "UPDATE paper_book SET cash = ?, updated_at = datetime('now') WHERE id = 1",
            (trade["cash_after"],),
        )
        conn.commit()
        return position_id
    except sqlite3.IntegrityError:
        conn.rollback()
        return None


def close_paper_position(conn: sqlite3.Connection, position_id: int,
                         exit_fields: dict, trade: dict) -> None:
    """Close a position + exit-order ledger row + cash credit atomically."""
    conn.execute(
        """UPDATE paper_positions SET status='CLOSED', exit_date=?, exit_fill_price=?,
             exit_charges=?, realized_pnl=?, exit_reason=?
           WHERE id=?""",
        (exit_fields["exit_date"], exit_fields["exit_fill_price"],
         exit_fields["exit_charges"], exit_fields["realized_pnl"],
         exit_fields["exit_reason"], position_id),
    )
    trade = dict(trade, position_id=position_id)
    conn.execute(
        f"INSERT INTO paper_trades ({','.join(_TRADE_COLS)}) "
        f"VALUES ({','.join('?' * len(_TRADE_COLS))})",
        [trade.get(c) for c in _TRADE_COLS],
    )
    conn.execute(
        "UPDATE paper_book SET cash = ?, updated_at = datetime('now') WHERE id = 1",
        (trade["cash_after"],),
    )
    conn.commit()


def upsert_paper_equity(conn: sqlite3.Connection, date: str, run_slot: str,
                        cash: float, margin_blocked: float, unrealized_pnl: float,
                        equity: float, realized_pnl_cum: float,
                        open_positions: int) -> None:
    conn.execute(
        """INSERT INTO paper_equity_log
             (date, run_slot, cash, margin_blocked, unrealized_pnl, equity,
              realized_pnl_cum, open_positions)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(date, run_slot) DO UPDATE SET
             cash=excluded.cash, margin_blocked=excluded.margin_blocked,
             unrealized_pnl=excluded.unrealized_pnl, equity=excluded.equity,
             realized_pnl_cum=excluded.realized_pnl_cum,
             open_positions=excluded.open_positions""",
        (date, run_slot, cash, margin_blocked, unrealized_pnl, equity,
         realized_pnl_cum, open_positions),
    )
    conn.commit()


def get_realized_pnl_cum(conn: sqlite3.Connection) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(realized_pnl), 0.0) FROM paper_positions WHERE status='CLOSED'"
    ).fetchone()
    return float(row[0])


def get_latest_equity_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM paper_equity_log ORDER BY id DESC LIMIT 1").fetchone()


def get_equity_curve(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM paper_equity_log ORDER BY date, run_slot").fetchall()


def get_recent_closed_paper_positions(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM paper_positions WHERE status='CLOSED' "
        "ORDER BY exit_date DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def get_paper_stats(conn: sqlite3.Connection) -> dict[str, dict]:
    """Per-strategy realized performance (attribution despite the shared book)."""
    rows = conn.execute(
        """SELECT strategy, COUNT(*) AS closed,
                  SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                  SUM(realized_pnl) AS realized
           FROM paper_positions WHERE status = 'CLOSED' GROUP BY strategy"""
    ).fetchall()
    return {
        r["strategy"]: {
            "closed": r["closed"], "wins": r["wins"] or 0,
            "win_rate": (r["wins"] or 0) / r["closed"] * 100 if r["closed"] else 0.0,
            "realized_pnl": r["realized"] or 0.0,
        }
        for r in rows
    }


# ---------------------------------------------------------------------------
# Strategy engine
# ---------------------------------------------------------------------------

def get_active_strategies(conn: sqlite3.Connection, channel: str | None = None) -> list[sqlite3.Row]:
    if channel:
        return conn.execute(
            "SELECT * FROM strategies WHERE status='ACTIVE' AND channel=? ORDER BY id",
            (channel,),
        ).fetchall()
    return conn.execute("SELECT * FROM strategies WHERE status='ACTIVE' ORDER BY id").fetchall()


def get_all_strategies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM strategies ORDER BY channel, id").fetchall()


def insert_strategy(conn: sqlite3.Connection, strategy: dict) -> int:
    cols = ("channel variant_key params_json retirable origin "
            "parent_variant_key generation_rationale").split()
    cur = conn.execute(
        f"INSERT INTO strategies ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        [strategy.get(c) for c in cols],
    )
    conn.commit()
    return cur.lastrowid


_DISCOVERY_COLS = ("date kind origin name direction entry_expr needs_indicator "
                   "gate_passed gate_reason gate_trades gate_oos_pf variant_key "
                   "source_url rationale").split()


def insert_discovery_log(conn: sqlite3.Connection, row: dict) -> int:
    cur = conn.execute(
        f"INSERT INTO discovery_log ({','.join(_DISCOVERY_COLS)}) "
        f"VALUES ({','.join('?' * len(_DISCOVERY_COLS))})",
        [row.get(c) for c in _DISCOVERY_COLS],
    )
    conn.commit()
    return cur.lastrowid


def get_discovery_log(conn: sqlite3.Connection, limit: int = 100,
                      kind: str | None = None) -> list[sqlite3.Row]:
    if kind:
        return conn.execute(
            "SELECT * FROM discovery_log WHERE kind=? ORDER BY id DESC LIMIT ?",
            (kind, limit)).fetchall()
    return conn.execute(
        "SELECT * FROM discovery_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def count_discovery_runs_today(conn: sqlite3.Connection, date: str) -> int:
    """How many discovery outcomes were logged today (throttle/once-a-day gate)."""
    return conn.execute(
        "SELECT COUNT(*) FROM discovery_log WHERE date=?", (date,)).fetchone()[0]


_LESSON_COLS = ("date", "trades_analyzed", "losers", "summary",
                "failure_patterns", "avoid", "seek", "avoid_fields",
                "seek_fields", "model")


def insert_trade_lessons(conn: sqlite3.Connection, row: dict) -> int:
    """Upsert the day's post-mortem lessons (one row per date; a re-run replaces)."""
    cur = conn.execute(
        f"INSERT INTO trade_lessons ({','.join(_LESSON_COLS)}) "
        f"VALUES ({','.join('?' * len(_LESSON_COLS))}) "
        f"ON CONFLICT(date) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in _LESSON_COLS if c != "date"),
        [row.get(c) for c in _LESSON_COLS],
    )
    conn.commit()
    return cur.lastrowid


def get_latest_trade_lessons(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Most recent post-mortem lessons, for injection into discovery/proposals."""
    return conn.execute(
        "SELECT * FROM trade_lessons ORDER BY date DESC, id DESC LIMIT 1").fetchone()


def count_trade_lessons_today(conn: sqlite3.Connection, date: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM trade_lessons WHERE date=?", (date,)).fetchone()[0]


def retire_strategy(conn: sqlite3.Connection, variant_key: str, reason: str, date: str) -> None:
    conn.execute(
        "UPDATE strategies SET status='RETIRED', retired_at=?, retired_reason=? "
        "WHERE variant_key=?",
        (date, reason, variant_key),
    )
    conn.commit()


def set_graduate_candidate(conn: sqlite3.Connection, variant_key: str, is_candidate: bool) -> None:
    conn.execute(
        "UPDATE strategies SET graduate_candidate=? WHERE variant_key=?",
        (int(is_candidate), variant_key),
    )
    conn.commit()


def upsert_strategy_daily_context(conn: sqlite3.Connection, date: str, run_slot: str,
                                  context: dict, avg_commodity_sentiment: float | None) -> None:
    """context is macro_regime.fetch_regime()'s return dict."""
    fields = {
        "dxy_close": context.get("dxy_close"),
        "dxy_return_pct": context.get("dxy_return_pct"),
        "dxy_regime": context.get("dxy_regime"),
        "us10y_yield": context.get("us10y_yield"),
        "us10y_change": context.get("us10y_change"),
        "sp500_return_pct": context.get("sp500_return_pct"),
        "usdinr": context.get("usdinr"),
        "usdinr_return_pct": context.get("usdinr_return_pct"),
        "vix": context.get("vix"),
        "vix_regime": context.get("vix_regime"),
        "risk_off": context.get("risk_off"),
        "global_crash": context.get("global_crash"),
        "avg_commodity_sentiment": avg_commodity_sentiment,
    }
    for key in ("risk_off", "global_crash"):
        if fields[key] is not None:
            fields[key] = int(fields[key])  # SQLite has no native bool

    cols = list(fields.keys())
    updates = ",".join(f"{c}=excluded.{c}" for c in cols)
    conn.execute(
        f"""INSERT INTO strategy_daily_context (date, run_slot, {','.join(cols)})
            VALUES (?,?,{','.join('?' * len(cols))})
            ON CONFLICT(date, run_slot) DO UPDATE SET {updates}""",
        (date, run_slot, *(fields[c] for c in cols)),
    )
    conn.commit()


def get_strategy_ledger_stats(conn: sqlite3.Connection) -> dict[str, dict]:
    """Per-variant closed-trade performance: trades, win rate, profit factor, pnl.
    Keyed by paper_positions.strategy (the variant_key)."""
    rows = conn.execute(
        """SELECT strategy,
                  COUNT(*) AS closed,
                  SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                  SUM(CASE WHEN realized_pnl > 0 THEN realized_pnl ELSE 0 END) AS gross_profit,
                  SUM(CASE WHEN realized_pnl <= 0 THEN -realized_pnl ELSE 0 END) AS gross_loss,
                  SUM(realized_pnl) AS realized_pnl
           FROM paper_positions WHERE status='CLOSED' GROUP BY strategy"""
    ).fetchall()
    stats = {}
    for r in rows:
        closed = r["closed"]
        gross_loss = r["gross_loss"] or 0.0
        gross_profit = r["gross_profit"] or 0.0
        stats[r["strategy"]] = {
            "closed": closed,
            "wins": r["wins"] or 0,
            "win_rate": (r["wins"] or 0) / closed * 100 if closed else 0.0,
            "realized_pnl": r["realized_pnl"] or 0.0,
            # None = no losing trades yet (undefined ratio, not a bad signal)
            "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        }
    return stats


def get_deployed_margin_by_strategy(conn: sqlite3.Connection) -> dict[str, float]:
    rows = conn.execute(
        "SELECT strategy, SUM(margin_blocked) AS deployed FROM paper_positions "
        "WHERE status='OPEN' GROUP BY strategy"
    ).fetchall()
    return {r["strategy"]: r["deployed"] or 0.0 for r in rows}


def get_total_margin_blocked(conn: sqlite3.Connection) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(margin_blocked), 0.0) FROM paper_positions WHERE status='OPEN'"
    ).fetchone()
    return float(row[0])


def get_latest_market_context(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM strategy_daily_context ORDER BY id DESC LIMIT 1").fetchone()


# ---------------------------------------------------------------------------
# Backtest results
# ---------------------------------------------------------------------------

_BT_STAT_COLS = (
    "trades wins losses win_rate avg_win avg_loss profit_factor expectancy_pct "
    "total_return_pct avg_r total_r max_drawdown_pct avg_bars_held long_trades "
    "short_trades compounded_return_pct"
).split()


def save_backtest(conn: sqlite3.Connection, result, note: str | None = None) -> int:
    """Persist a backtest.BacktestResult (run row + trades + stats). Returns the
    new run id. Everything writes under one transaction."""
    risk_frac = config.PAPER_RISK_PCT_PER_TRADE / 100.0
    cur = conn.execute(
        """INSERT INTO backtest_runs
             (provider, data_from, data_to, bars, commodities, cost_pct, risk_frac, note)
           VALUES (?,?,?,?,?,?,?,?)""",
        (result.provider, result.data_from, result.data_to, result.bars,
         len(result.commodities), result.cost_pct, risk_frac, note),
    )
    run_id = cur.lastrowid

    conn.executemany(
        """INSERT INTO backtest_trades
             (run_id, channel, commodity, direction, entry_date, entry_price,
              exit_date, exit_price, status, bars_held, risk_pct, gross_pnl_pct,
              pnl_pct, r_multiple)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(run_id, t.channel, t.commodity, t.direction, t.entry_date, t.entry_price,
          t.exit_date, t.exit_price, t.status, t.bars_held, t.risk_pct,
          t.gross_pnl_pct, t.pnl_pct, t.r_multiple) for t in result.trades],
    )

    stat_rows = []
    for name, stats in result.channel_stats.items():
        stat_rows.append(("CHANNEL", name, stats))
    for name, stats in result.commodity_stats.items():
        stat_rows.append(("COMMODITY", name, stats))
    stat_rows.append(("OVERALL", "ALL", result.overall))
    conn.executemany(
        f"""INSERT INTO backtest_stats (run_id, scope, name, {','.join(_BT_STAT_COLS)})
            VALUES (?,?,?,{','.join('?' * len(_BT_STAT_COLS))})""",
        [(run_id, scope, name, *(stats.get(c) for c in _BT_STAT_COLS))
         for scope, name, stats in stat_rows],
    )
    conn.commit()
    return run_id


def get_backtest_runs(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM backtest_runs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()


def get_latest_backtest_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM backtest_runs ORDER BY id DESC LIMIT 1").fetchone()


def get_backtest_stats(conn: sqlite3.Connection, run_id: int,
                       scope: str | None = None) -> list[sqlite3.Row]:
    if scope:
        return conn.execute(
            "SELECT * FROM backtest_stats WHERE run_id=? AND scope=? ORDER BY total_r DESC",
            (run_id, scope),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM backtest_stats WHERE run_id=? ORDER BY scope, total_r DESC",
        (run_id,),
    ).fetchall()


def get_backtest_trades(conn: sqlite3.Connection, run_id: int,
                        channel: str | None = None) -> list[sqlite3.Row]:
    if channel:
        return conn.execute(
            "SELECT * FROM backtest_trades WHERE run_id=? AND channel=? "
            "ORDER BY exit_date, entry_date",
            (run_id, channel),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM backtest_trades WHERE run_id=? ORDER BY exit_date, entry_date",
        (run_id,),
    ).fetchall()
