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
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_pick
  ON picks(commodity) WHERE status = 'ACTIVE';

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
  rationale TEXT,
  status TEXT NOT NULL DEFAULT 'OPEN',
  exit_date TEXT, exit_fill_price REAL, exit_charges REAL,
  realized_pnl REAL, exit_reason TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_paper_pos
  ON paper_positions(commodity) WHERE status = 'OPEN';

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
    _seed(conn)
    return conn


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
    """Insert a new ACTIVE pick. Returns its id, or None if the commodity
    already has one (either direction — one active pick per commodity)."""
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


def get_open_paper_position(conn: sqlite3.Connection, commodity: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM paper_positions WHERE status = 'OPEN' AND commodity = ?",
        (commodity,),
    ).fetchone()


_POSITION_COLS = (
    "strategy commodity trade_symbol direction pick_id lots multiplier lot_desc "
    "entry_date entry_ref_price entry_fill_price entry_charges margin_blocked "
    "target_price stop_price rationale"
).split()

_TRADE_COLS = (
    "position_id strategy commodity trade_symbol direction side trade_date run_slot "
    "lots multiplier ref_price fill_price turnover brokerage ctt exch_txn sebi "
    "stamp gst total_charges cash_delta cash_after reason"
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
