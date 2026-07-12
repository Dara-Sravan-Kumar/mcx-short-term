"""Static web dashboard — a self-contained HTML snapshot of the SQLite state,
rewritten at the end of every run (data/dashboard.html).

Everything is read straight from the DB, so the page can also be regenerated
offline with `python -m mcxbot.web_dashboard`. No external assets, no JS
frameworks: inline CSS + a server-side-rendered SVG equity curve, so the file
opens from file:// with zero network access. Light/dark follows the OS theme.
"""
from __future__ import annotations

import html
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import config
from mcxbot import db

_CSS = """
  :root {
    --page:#f9f9f7; --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e;
    --muted:#898781; --grid:#e1e0d9; --border:rgba(11,11,11,.10);
    --accent:#2a78d6; --gain:#2a78d6; --loss:#e34948;
    --good:#0ca30c; --goodtext:#006300; --warn:#fab219; --crit:#d03b3b;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --page:#0d0d0d; --surface:#1a1a19; --ink:#fff; --ink2:#c3c2b7;
      --muted:#898781; --grid:#2c2c2a; --border:rgba(255,255,255,.10);
      --accent:#3987e5; --gain:#3987e5; --loss:#e66767; --goodtext:#0ca30c;
    }
  }
  * { box-sizing:border-box }
  body { margin:0; background:var(--page); color:var(--ink);
         font:14.5px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif }
  .wrap { max-width:1150px; margin:0 auto; padding:34px 22px 60px }
  .eyebrow { font-size:11px; font-weight:700; letter-spacing:.14em;
             text-transform:uppercase; color:var(--muted); margin:0 0 5px }
  h1 { font-size:25px; margin:0 0 4px }
  .sub { color:var(--ink2); margin:0 0 16px }
  .chips { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:26px }
  .chip { display:inline-flex; align-items:center; gap:7px; font-size:12.5px;
          font-weight:600; padding:4px 12px; border-radius:999px;
          border:1px solid var(--border); background:var(--surface) }
  .chip .dot { width:8px; height:8px; border-radius:50%; flex:none }
  .dot.g { background:var(--good) } .dot.w { background:var(--warn) }
  .dot.c { background:var(--crit) }
  .tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr));
           gap:12px; margin-bottom:30px }
  .tile { background:var(--surface); border:1px solid var(--border);
          border-radius:10px; padding:14px 16px 12px }
  .tile .k { font-size:10.5px; font-weight:700; letter-spacing:.12em;
             text-transform:uppercase; color:var(--muted); margin-bottom:5px }
  .tile .v { font-size:24px; font-weight:700; line-height:1.1;
             font-variant-numeric:tabular-nums }
  .tile .d { font-size:12px; color:var(--ink2); margin-top:4px }
  section { margin-bottom:34px }
  h2 { font-size:17px; margin:0 0 4px }
  .lede { color:var(--ink2); font-size:13px; margin:0 0 12px }
  .card { background:var(--surface); border:1px solid var(--border);
          border-radius:10px; padding:16px 18px }
  .tscroll { overflow-x:auto }
  table { border-collapse:collapse; width:100%; font-size:13px }
  th { text-align:left; font-size:10.5px; font-weight:700; letter-spacing:.1em;
       text-transform:uppercase; color:var(--muted); padding:7px 12px 7px 0;
       border-bottom:1px solid var(--grid); white-space:nowrap }
  td { padding:7px 12px 7px 0; border-bottom:1px solid var(--grid);
       white-space:nowrap; vertical-align:top }
  td.num, th.num { text-align:right; font-variant-numeric:tabular-nums }
  td.wrapcell { white-space:normal; min-width:260px; max-width:520px;
                color:var(--ink2); font-size:12.5px }
  tr:last-child td { border-bottom:none }
  .pos { color:var(--goodtext); font-weight:600 }
  .neg { color:var(--loss); font-weight:600 }
  .long { color:var(--goodtext); font-weight:700 }
  .short { color:var(--loss); font-weight:700 }
  .b { font-weight:600 }
  .pill { display:inline-block; font-size:10.5px; font-weight:700;
          letter-spacing:.06em; padding:1px 8px; border-radius:999px;
          border:1px solid var(--border); color:var(--ink2) }
  .pill.grad { color:var(--goodtext); border-color:var(--good) }
  .empty { color:var(--muted); font-size:13px; padding:6px 0 }
  ul.warn { margin:0; padding-left:20px; font-size:13px }
  ul.warn li { margin-bottom:5px; max-width:80ch }
  svg { display:block; width:100%; height:auto }
  footer { color:var(--muted); font-size:12px; border-top:1px solid var(--grid);
           padding-top:14px }
  code { font-size:12px; background:var(--page); border:1px solid var(--border);
         padding:1px 5px; border-radius:4px }
"""


def _e(v) -> str:
    return html.escape(str(v)) if v is not None else "-"


def _inr(v, dash="-") -> str:
    return f"{v:,.0f}" if isinstance(v, (int, float)) else dash


def _num(v, spec=".2f", dash="-") -> str:
    return format(v, spec) if isinstance(v, (int, float)) else dash


def _signed(v, spec="+.2f", suffix="") -> str:
    if not isinstance(v, (int, float)):
        return "-"
    cls = "pos" if v > 0 else ("neg" if v < 0 else "")
    return f'<span class="{cls}">{format(v, spec)}{suffix}</span>'


def _dir(direction: str) -> str:
    cls = "long" if direction == "LONG" else "short"
    return f'<span class="{cls}">{_e(direction)}</span>'


def _pick_pnl_pct(row) -> float | None:
    if row["exit_price"] is None:
        return None
    sign = 1 if row["direction"] == "LONG" else -1
    return sign * (row["exit_price"] - row["entry_price"]) / row["entry_price"] * 100


# ---------------------------------------------------------------- SVG chart
def _equity_svg(curve: list[sqlite3.Row]) -> str:
    """Equity line with area fill, hairline grid and an emphasized endpoint.
    Pure server-side SVG; per-point <title> supplies the hover detail."""
    if len(curve) < 2:
        return '<p class="empty">Equity curve appears after a couple of runs.</p>'
    W, H, padL, padR, padT, padB = 720, 200, 62, 14, 12, 24
    vals = [r["equity"] for r in curve]
    lo, hi = min(vals), max(vals)
    spread = (hi - lo) or max(abs(hi), 1.0) * 0.01
    lo -= spread * 0.08
    hi += spread * 0.08
    n = len(curve)
    x = lambda i: padL + i * (W - padL - padR) / (n - 1)
    y = lambda v: padT + (hi - v) / (hi - lo) * (H - padT - padB)

    pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
    area = (f"M{x(0):.1f},{H - padB} L" + pts.replace(" ", " L")
            + f" L{x(n - 1):.1f},{H - padB} Z")
    parts = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Paper book equity curve">']
    for k in range(4):
        gv = lo + (hi - lo) * k / 3
        gy = y(gv)
        parts.append(f'<line x1="{padL}" y1="{gy:.1f}" x2="{W - padR}" y2="{gy:.1f}" '
                     f'stroke="var(--grid)" stroke-width="1"/>')
        parts.append(f'<text x="{padL - 8}" y="{gy + 4:.1f}" text-anchor="end" '
                     f'font-size="10.5" fill="var(--muted)">{gv / 1000:,.0f}k</text>')
    parts.append(f'<path d="{area}" fill="var(--accent)" opacity="0.10"/>')
    parts.append(f'<polyline points="{pts}" fill="none" stroke="var(--accent)" '
                 f'stroke-width="2" stroke-linejoin="round"/>')
    # sparse date ticks
    step = max(1, (n - 1) // 5)
    for i in range(0, n, step):
        parts.append(f'<text x="{x(i):.1f}" y="{H - 8}" text-anchor="middle" '
                     f'font-size="10.5" fill="var(--muted)">{_e(curve[i]["date"][5:])}</text>')
    # hover targets + emphasized endpoint
    for i, r in enumerate(curve):
        parts.append(
            f'<circle cx="{x(i):.1f}" cy="{y(r["equity"]):.1f}" r="7" fill="transparent">'
            f'<title>{_e(r["date"])} {_e(r["run_slot"])}: equity Rs {r["equity"]:,.0f} '
            f'(cash {r["cash"]:,.0f}, margin {r["margin_blocked"]:,.0f}, '
            f'unrealized {r["unrealized_pnl"]:+,.0f})</title></circle>')
    parts.append(f'<circle cx="{x(n - 1):.1f}" cy="{y(vals[-1]):.1f}" r="4" '
                 f'fill="var(--accent)"/>')
    parts.append("</svg>")
    return "".join(parts)


# ------------------------------------------------------------------ sections
def _tiles(book, eq, stats) -> str:
    starting = book["starting_cash"] if book else config.PAPER_STARTING_CASH
    equity = eq["equity"] if eq else starting
    ret_pct = (equity / starting - 1) * 100 if starting else 0.0
    tiles = [
        ("Book equity (Rs)", _inr(equity), _signed(ret_pct, "+.2f", "%") + " since start"),
        ("Cash free (Rs)", _inr(eq["cash"] if eq else starting),
         f"margin blocked {_inr(eq['margin_blocked'] if eq else 0)}"),
        ("Unrealized P&amp;L (Rs)", _signed(eq["unrealized_pnl"] if eq else 0.0, "+,.0f"),
         f"{eq['open_positions'] if eq else 0} open position(s)"),
        ("Realized P&amp;L (Rs)", _signed(eq["realized_pnl_cum"] if eq else 0.0, "+,.0f"),
         "cumulative, after charges"),
        ("Closed picks", f"{stats['closed']}",
         f"win rate {stats['win_rate']:.0f}%" if stats["closed"] else "no closed picks yet"),
    ]
    cells = "".join(
        f'<div class="tile"><div class="k">{k}</div><div class="v">{v}</div>'
        f'<div class="d">{d}</div></div>' for k, v, d in tiles)
    return f'<div class="tiles">{cells}</div>'


def _open_positions_table(rows) -> str:
    if not rows:
        return '<p class="empty">No open paper positions.</p>'
    body = "".join(
        f"<tr><td class='b'>{_e(r['commodity'])}</td><td>{_dir(r['direction'])}</td>"
        f"<td>{_e(r['strategy'])}</td><td class='num'>{r['lots']}</td>"
        f"<td>{_e(r['entry_date'])}</td><td class='num'>{_num(r['entry_fill_price'])}</td>"
        f"<td class='num'>{_num(r['target_price'])}</td>"
        f"<td class='num'>{_num(r['stop_price'])}</td>"
        f"<td class='num'>{_inr(r['margin_blocked'])}</td></tr>"
        for r in rows)
    return ('<div class="tscroll"><table><thead><tr><th>Commodity</th><th>Dir</th>'
            "<th>Strategy</th><th class='num'>Lots</th><th>Entry date</th>"
            "<th class='num'>Fill</th><th class='num'>Target</th>"
            "<th class='num'>Stop</th><th class='num'>Margin (Rs)</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


def _active_picks_table(rows) -> str:
    if not rows:
        return '<p class="empty">No active picks.</p>'
    body = "".join(
        f"<tr><td class='b'>{_e(r['commodity'])}</td><td>{_dir(r['direction'])}</td>"
        f"<td>{_e(r['channel'])}</td><td>{_e(r['entry_date'])}</td>"
        f"<td class='num'>{_num(r['entry_price'])}</td>"
        f"<td class='num'>{_num(r['target_price'])}</td>"
        f"<td class='num'>{_num(r['stop_price'])}</td>"
        f"<td class='num'>{_num(r['rsi_at_entry'], '.0f')}</td>"
        f"<td class='wrapcell'>{_e(r['rationale'])}</td></tr>"
        for r in rows)
    return ('<div class="tscroll"><table><thead><tr><th>Commodity</th><th>Dir</th>'
            "<th>Channel</th><th>Since</th><th class='num'>Entry</th>"
            "<th class='num'>Target</th><th class='num'>Stop</th>"
            "<th class='num'>RSI</th><th>Rationale</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


def _closed_picks_table(rows) -> str:
    if not rows:
        return '<p class="empty">Nothing closed yet.</p>'
    body = "".join(
        f"<tr><td class='b'>{_e(r['commodity'])}</td><td>{_dir(r['direction'])}</td>"
        f"<td>{_e(r['channel'])}</td><td>{_e(r['status'])}</td>"
        f"<td>{_e(r['entry_date'])}</td><td>{_e(r['exit_date'])}</td>"
        f"<td class='num'>{_num(r['entry_price'])}</td>"
        f"<td class='num'>{_num(r['exit_price'])}</td>"
        f"<td class='num'>{_signed(_pick_pnl_pct(r), '+.2f', '%')}</td></tr>"
        for r in rows)
    return ('<div class="tscroll"><table><thead><tr><th>Commodity</th><th>Dir</th>'
            "<th>Channel</th><th>Exit status</th><th>Entered</th><th>Exited</th>"
            "<th class='num'>Entry</th><th class='num'>Exit</th>"
            "<th class='num'>P&amp;L %</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div>")


def _fleet_table(strategies, ledger_stats) -> str:
    active = [s for s in strategies if s["status"] == "ACTIVE"]
    if not active:
        return '<p class="empty">No strategy variants registered yet.</p>'
    rows = []
    for s in active:
        st = ledger_stats.get(s["variant_key"], {})
        params = "defaults"
        if s["params_json"]:
            try:
                loaded = json.loads(s["params_json"])
                toggles = loaded.pop("_toggles", [])
                bits = [f"{k}={v}" for k, v in loaded.items()]
                bits += [f"+{t}" for t in toggles]
                params = ", ".join(bits) or "defaults"
            except (json.JSONDecodeError, TypeError):
                params = "unparseable"
        grad = ('<span class="pill grad">GRADUATE CANDIDATE</span>'
                if s["graduate_candidate"] else "")
        pf = st.get("profit_factor")
        rows.append(
            f"<tr><td class='b'>{_e(s['variant_key'])} {grad}</td>"
            f"<td>{_e(s['channel'])}</td><td>{_e(s['origin'])}</td>"
            f"<td class='num'>{st.get('closed', 0)}</td>"
            f"<td class='num'>{_num(st.get('win_rate'), '.0f')}</td>"
            f"<td class='num'>{_num(pf) if pf is not None else '-'}</td>"
            f"<td class='num'>{_signed(st.get('realized_pnl'), '+,.0f')}</td>"
            f"<td class='wrapcell'>{_e(params)}</td></tr>")
    return ('<div class="tscroll"><table><thead><tr><th>Variant</th><th>Channel</th>'
            "<th>Origin</th><th class='num'>Closed</th><th class='num'>Win %</th>"
            "<th class='num'>PF</th><th class='num'>Realized (Rs)</th>"
            "<th>Parameters</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>")


def _sentiment_table(rows) -> str:
    if not rows:
        return '<p class="empty">No sentiment scored yet.</p>'
    body = "".join(
        f"<tr><td class='b'>{_e(r['commodity'])}</td>"
        f"<td class='num'>{_signed(r['score'], '+.2f')}</td>"
        f"<td class='num'>{_num(r['confidence'], '.0%')}</td>"
        f"<td>{_e(r['date'])}</td><td class='wrapcell'>{_e(r['summary'])}</td></tr>"
        for r in rows)
    return ('<div class="tscroll"><table><thead><tr><th>Commodity</th>'
            "<th class='num'>Score</th><th class='num'>Conf</th><th>As of</th>"
            f"<th>Summary</th></tr></thead><tbody>{body}</tbody></table></div>")


def _macro_line(ctx) -> str:
    if ctx is None:
        return ""
    bits = []
    if ctx["dxy_close"] is not None:
        bits.append(f"DXY {ctx['dxy_close']:.2f} ({_e(ctx['dxy_regime'])})")
    if ctx["us10y_yield"] is not None:
        bits.append(f"US10Y {ctx['us10y_yield']:.2f}%")
    if ctx["usdinr"] is not None:
        bits.append(f"USDINR {ctx['usdinr']:.2f}")
    if ctx["vix"] is not None:
        bits.append(f"VIX {ctx['vix']:.1f} ({_e(ctx['vix_regime'])})")
    if ctx["risk_off"]:
        bits.append("RISK-OFF")
    if not bits:
        return ""
    return (f'<p class="lede">Macro ({_e(ctx["date"])}): '
            + " &nbsp;·&nbsp; ".join(bits) + "</p>")


def render_html(conn: sqlite3.Connection) -> str:
    last_run = db.get_last_run(conn)
    book = db.get_paper_book(conn)
    eq = db.get_latest_equity_row(conn)
    curve = db.get_equity_curve(conn)
    stats = db.get_closed_picks_stats(conn)
    open_pos = db.get_open_paper_positions(conn)
    active_picks = db.get_active_picks(conn)
    closed_picks = db.get_recent_closed_picks(conn, limit=15)
    strategies = db.get_all_strategies(conn)
    ledger_stats = db.get_strategy_ledger_stats(conn)
    macro = db.get_latest_market_context(conn)
    sentiments = conn.execute(
        """SELECT s.* FROM sentiment_log s
           JOIN (SELECT commodity, MAX(id) AS mid FROM sentiment_log
                 GROUP BY commodity) m ON m.mid = s.id
           ORDER BY s.commodity"""
    ).fetchall()

    run_warnings = []
    if last_run and last_run["warnings"]:
        # db.log_run stores warnings joined with "; "
        run_warnings = [w for w in last_run["warnings"].split("; ") if w.strip()]

    if last_run:
        run_chip = (f'<span class="chip"><span class="dot g"></span>Last run '
                    f'{_e(last_run["run_date"])} {_e(last_run["run_slot"])} · '
                    f'provider {_e(last_run["provider"])} · '
                    f'{last_run["commodities_scanned"]} commodities</span>')
    else:
        run_chip = '<span class="chip"><span class="dot w"></span>No runs logged yet</span>'
    warn_chip = (f'<span class="chip"><span class="dot w"></span>'
                 f'{len(run_warnings)} warning(s) last run</span>'
                 if run_warnings else
                 '<span class="chip"><span class="dot g"></span>No warnings last run</span>')
    orders_chip = ('<span class="chip"><span class="dot w"></span>Real orders OFF '
                   "(paper)</span>" if not config.PLACE_ORDER_ENABLED else
                   '<span class="chip"><span class="dot c"></span>REAL ORDERS ENABLED</span>')

    warn_section = ""
    if run_warnings:
        items = "".join(f"<li>{_e(w)}</li>" for w in run_warnings)
        warn_section = (f'<section><h2>Warnings (last run)</h2><div class="card">'
                        f'<ul class="warn">{items}</ul></div></section>')

    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MCXBot — Live Paper Book</title>
<style>{_CSS}</style></head><body>
<div class="wrap">
  <p class="eyebrow">MCXBot · MCX Commodity Futures · Paper Trading</p>
  <h1>Live Paper Book</h1>
  <p class="sub">Regenerated from data/mcxbot.db after every run · {generated}</p>
  <div class="chips">{run_chip}{warn_chip}{orders_chip}</div>
  {_tiles(book, eq, stats)}
  <section>
    <h2>Equity curve (Rs)</h2>
    <p class="lede">Mark-to-market book equity per run: cash + blocked margin + unrealized P&amp;L. Hover a point for the breakdown.</p>
    <div class="card">{_equity_svg(curve)}</div>
  </section>
  <section>
    <h2>Open paper positions</h2>
    <div class="card">{_open_positions_table(open_pos)}</div>
  </section>
  <section>
    <h2>Active picks</h2>
    {_macro_line(macro)}
    <div class="card">{_active_picks_table(active_picks)}</div>
  </section>
  <section>
    <h2>Recently closed picks</h2>
    <div class="card">{_closed_picks_table(closed_picks)}</div>
  </section>
  <section>
    <h2>Strategy fleet (active variants)</h2>
    <p class="lede">Per-variant realized performance from the shared paper book. Variants graduate at ≥{config.STRATEGY_GRADUATE_WIN_RATE:.0f}% win rate over {config.STRATEGY_GRADUATE_MIN_TRADES}+ trades; losers retire below {config.STRATEGY_RETIREMENT_WIN_RATE_FLOOR:.0f}% after {config.STRATEGY_MIN_TRADES_FOR_RETIREMENT} trades.</p>
    <div class="card">{_fleet_table(strategies, ledger_stats)}</div>
  </section>
  <section>
    <h2>Latest sentiment</h2>
    <div class="card">{_sentiment_table(sentiments)}</div>
  </section>
  {warn_section}
  <footer>
    MCXBot · paper trading only (real order placement hard-disabled) ·
    regenerate manually with <code>python -m mcxbot.web_dashboard</code>
  </footer>
</div>
</body></html>"""


def write(conn: sqlite3.Connection, path: Path | None = None) -> Path:
    """Render and write the dashboard HTML; returns the output path."""
    path = Path(path) if path else config.DASHBOARD_HTML_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_html(conn), encoding="utf-8")
    return path


if __name__ == "__main__":
    connection = db.connect()
    out = write(connection)
    connection.close()
    print(f"Dashboard written: {out.resolve().as_uri()}")
