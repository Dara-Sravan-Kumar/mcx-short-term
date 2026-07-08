"""Rich terminal dashboard — clean, scannable, no emojis (Windows console)."""
from __future__ import annotations

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich import box

import config

console = Console()

_CHANNEL_STYLE = {
    "NEWS": "yellow", "PULLBACK": "magenta",
    "ORDERFLOW": "blue", "LIQUIDITY_SWEEP": "dark_orange", "FVG": "bright_magenta",
    "ANCHORED_VWAP": "bright_blue", "VOLUME_PROFILE": "gold3", "BREAKOUT_52W": "bright_green",
}  # TECHNICAL (and anything unmatched) falls back to "cyan"

_DIR_STYLE = {"LONG": "green", "SHORT": "red"}


def _base_channel(channel: str) -> str:
    """Strip a variant key (e.g. "PULLBACK_v2") back to its base channel."""
    for prefix in (*config.EVOLVING_CHANNELS, "NEWS"):
        if channel == prefix or channel.startswith(prefix + "_"):
            return prefix
    return channel


def _fmt(v, spec=".2f", dash="-"):
    return format(v, spec) if isinstance(v, (int, float)) else dash


def _dir(direction: str) -> str:
    return f"[{_DIR_STYLE.get(direction, 'white')}]{direction}[/]"


def render(run_date: str, run_slot: str, data_date: str, provider: str,
           commodities_scanned: int, llm_status: str,
           exits: list[dict], active_picks: list[dict], new_picks: list[dict],
           stats: dict, warnings: list[str], discord_status: str,
           paper_entries: list[dict] | None = None,
           paper_exits: list[dict] | None = None, paper_book: dict | None = None,
           market_context: dict | None = None) -> None:
    console.print()
    console.print(Panel(
        f"[bold cyan]MCXBOT[/] - MCX Commodity Short-Term Report\n"
        f"Run: [bold]{run_date} {run_slot}[/]   Data date: [bold]{data_date}[/]   "
        f"Provider: [bold]{provider}[/]   Commodities: [bold]{commodities_scanned}[/]\n"
        f"Sentiment: [bold]{llm_status}[/]   Discord: [bold]{discord_status}[/]",
        box=box.DOUBLE, style="cyan",
    ))

    # 0. MACRO CONTEXT -----------------------------------------------------
    if market_context:
        ctx = market_context
        bits = []
        if ctx.get("dxy_close") is not None:
            bits.append(f"DXY {ctx['dxy_close']:.2f} ({ctx.get('dxy_regime', '?')})")
        if ctx.get("us10y_yield") is not None:
            bits.append(f"US10Y {ctx['us10y_yield']:.2f}%")
        if ctx.get("sp500_return_pct") is not None:
            bits.append(f"S&P {ctx['sp500_return_pct']:+.2f}%")
        if ctx.get("usdinr") is not None:
            bits.append(f"USDINR {ctx['usdinr']:.2f}")
        if ctx.get("vix") is not None:
            bits.append(f"VIX {ctx['vix']:.1f} ({ctx.get('vix_regime', '?')})")
        if ctx.get("risk_off"):
            bits.append("[bold red]RISK-OFF[/]")
        if bits:
            console.print(Panel("   ".join(bits), title="[bold]0. MACRO CONTEXT[/]",
                                border_style="white"))

    # 1. EXIT SIGNALS ------------------------------------------------------
    t = Table(box=box.SIMPLE_HEAVY, expand=True)
    for col in ("Commodity", "Dir", "Status", "Entry Dt", "Entry", "Exit Px",
                "P&L %", "Reason"):
        t.add_column(col, overflow="fold")
    if exits:
        for e in exits:
            pnl = e["pnl_pct"]
            pnl_style = "green" if pnl > 0 else "red"
            t.add_row(
                e["commodity"], _dir(e["direction"]), e["status"], e["entry_date"],
                _fmt(e["entry_price"]), _fmt(e["exit_price"]),
                f"[{pnl_style}]{pnl:+.2f}[/]", e["exit_reason"],
            )
    else:
        t.add_row("-", "-", "-", "-", "-", "-", "-", "No exit signals this run")
    console.print(Panel(t, title="[bold red]1. EXIT SIGNALS (Suggested to Close)[/]",
                        border_style="red"))

    # 2. ACTIVE PICKS ------------------------------------------------------
    t = Table(box=box.SIMPLE_HEAVY, expand=True)
    for col in ("Commodity", "Dir", "Entry Dt", "Entry", "LTP", "Target", "Stop",
                "% to Tgt", "% to Stop", "Sent"):
        t.add_column(col, overflow="fold")
    if active_picks:
        for p in active_picks:
            t.add_row(
                p["commodity"], _dir(p["direction"]), p["entry_date"],
                _fmt(p["entry_price"]), _fmt(p.get("ltp")),
                _fmt(p["target_price"]), _fmt(p["stop_price"]),
                _fmt(p.get("pct_to_target"), "+.1f"), _fmt(p.get("pct_to_stop"), "+.1f"),
                _fmt(p.get("sentiment"), "+.2f"),
            )
    else:
        t.add_row("-", "-", "-", "-", "-", "-", "-", "-", "-", "-")
    console.print(Panel(t, title="[bold blue]2. ACTIVE PICKS (Being Tracked)[/]",
                        border_style="blue"))

    # 3. NEW PICKS ---------------------------------------------------------
    t = Table(box=box.SIMPLE_HEAVY, expand=True)
    for col in ("Commodity", "Dir", "Ch", "Entry", "Target", "Stop", "R:R",
                "RSI", "Sent", "Rationale"):
        t.add_column(col, overflow="fold")
    if new_picks:
        for p in new_picks:
            ch = p.get("channel", "TECHNICAL")
            ch_style = _CHANNEL_STYLE.get(_base_channel(ch), "cyan")
            t.add_row(
                p["commodity"], _dir(p["direction"]), f"[{ch_style}]{ch}[/]",
                _fmt(p["entry_price"]), _fmt(p["target_price"]),
                _fmt(p["stop_price"]), _fmt(p.get("reward_risk"), ".1f"),
                _fmt(p.get("rsi_at_entry"), ".0f"), _fmt(p.get("sentiment_at_entry"), "+.2f"),
                p.get("rationale", ""),
            )
    else:
        t.add_row("-", "-", "-", "-", "-", "-", "-", "-", "-",
                  "No new setups met all entry criteria this run")
    console.print(Panel(t, title="[bold green]3. NEW MCX PICKS THIS RUN[/]",
                        border_style="green"))

    # 4. PAPER BOOK --------------------------------------------------------
    if paper_book is not None:
        header = (
            f"Equity: [bold]INR {paper_book['equity']:,.0f}[/] "
            f"({paper_book['total_return_pct']:+.2f}% on {paper_book['starting_cash']:,.0f})   "
            f"Cash: [bold]{paper_book['cash']:,.0f}[/]   "
            f"Margin: {paper_book['margin_blocked']:,.0f} "
            f"({paper_book['margin_utilization_pct']:.0f}% used)   "
            f"Unrealized: {paper_book['unrealized_pnl']:+,.0f}   "
            f"Realized (cum): {paper_book['realized_pnl_cum']:+,.0f}"
        )
        strat_bits = []
        for name, st in paper_book.get("strategy_stats", {}).items():
            if st["closed"]:
                strat_bits.append(f"{name}: {st['closed']} closed / "
                                  f"{st['win_rate']:.0f}% wins / {st['realized_pnl']:+,.0f}")
        if strat_bits:
            header += "\n" + "   ".join(strat_bits)

        t = Table(box=box.SIMPLE_HEAVY, expand=True)
        for col in ("Commodity", "Dir", "Strat", "Lots", "Entry Fill", "LTP",
                    "Margin", "Unrl P&L", "Target", "Stop"):
            t.add_column(col, overflow="fold")
        if paper_book["open_positions"]:
            for p in paper_book["open_positions"]:
                pnl_style = "green" if p["unrealized_pnl"] >= 0 else "red"
                t.add_row(
                    p["commodity"], _dir(p["direction"]), p["strategy"],
                    str(p["lots"]), _fmt(p["entry_fill_price"]), _fmt(p["ltp"]),
                    _fmt(p["margin_blocked"], ",.0f"),
                    f"[{pnl_style}]{p['unrealized_pnl']:+,.0f}[/]",
                    _fmt(p["target_price"]), _fmt(p["stop_price"]),
                )
        else:
            t.add_row("-", "-", "-", "-", "-", "-", "-", "-", "-",
                      "No open paper positions")

        action_lines = []
        for a in (paper_entries or []):
            if a["action"] == "OPEN":
                action_lines.append(
                    f"[green]OPEN[/] {_dir(a['direction'])} {a['commodity']} "
                    f"[{a['strategy']}] {a['lots']} lot(s) @ {a['fill_price']:.2f}, "
                    f"margin {a['margin_blocked']:,.0f} "
                    f"(tgt {a['target_price']:.2f} / stop {a['stop_price']:.2f})")
            else:
                action_lines.append(
                    f"[yellow]SKIP[/] {a['commodity']} {a['direction']} "
                    f"[{a['strategy']}] {a['note']}")
        for a in (paper_exits or []):
            pnl_style = "green" if a["realized_pnl"] >= 0 else "red"
            action_lines.append(
                f"[{pnl_style}]CLOSE[/] {_dir(a['direction'])} {a['commodity']} "
                f"[{a['strategy']}] {a['lots']} lot(s) @ {a['fill_price']:.2f} "
                f"([{pnl_style}]{a['realized_pnl']:+,.0f} / {a['realized_pct']:+.2f}%[/]) "
                f"{a['status']}")
        body = header + "\n" + ("\n".join(action_lines) + "\n" if action_lines else "")
        console.print(Panel(Group(body, t),
                            title="[bold cyan]4. PAPER BOOK (virtual futures, shared)[/]",
                            border_style="cyan"))

    # 5. SUMMARY -----------------------------------------------------------
    summary = (
        f"Closed picks (all time): [bold]{stats['closed']}[/]   "
        f"Win rate: [bold]{stats['win_rate']:.0f}%[/]   "
        f"Avg win: [green]{stats['avg_win']:+.2f}%[/]   "
        f"Avg loss: [red]{stats['avg_loss']:+.2f}%[/]"
    )
    console.print(Panel(summary, title="[bold]5. SUMMARY[/]", border_style="white"))

    if warnings:
        console.print(Panel("\n".join(f"- {w}" for w in warnings),
                            title="[bold yellow]WARNINGS[/]", border_style="yellow"))
    console.print()
