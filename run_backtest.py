"""Backtest orchestrator — fetch a stretch of daily history and measure each
strategy channel's edge over it, then persist the result for the dashboard's
Backtest mode.

Usage:
    python run_backtest.py [--period 1y] [--no-save] [--channels TECHNICAL,PULLBACK]

Data provider is the same factory the live run uses (Fyers if authorized, else
Dhan, else yfinance international proxies), so the backtest sees the same price
series the bot trades on. Results are written to the backtest_* tables in
data/mcxbot.db and echoed as a ranking table.
"""
from __future__ import annotations

import argparse
import sys

from dotenv import load_dotenv

import config
from mcxbot import backtest, data_providers, db


def _fmt_pf(pf) -> str:
    return f"{pf:.2f}" if isinstance(pf, (int, float)) else "  -  "


def _print_ranking(result: backtest.BacktestResult) -> None:
    print()
    print(f"Backtest window: {result.data_from} -> {result.data_to} "
          f"({result.bars} bars, {len(result.commodities)} commodities, "
          f"provider {result.provider})")
    print(f"Round-trip cost applied per trade: {result.cost_pct:.3f}% of price")
    print()
    header = (f"{'RANK':<5}{'CHANNEL':<17}{'TRADES':>7}{'WIN%':>7}{'PF':>7}"
              f"{'EXP%':>8}{'TOTRET%':>9}{'TOTAL R':>9}{'MAXDD%':>8}")
    print(header)
    print("-" * len(header))
    if not result.ranking:
        print("(no trades generated over this window)")
    for rank, ch in enumerate(result.ranking, 1):
        s = result.channel_stats[ch]
        print(f"{rank:<5}{ch:<17}{s['trades']:>7}{s['win_rate']:>6.0f}%"
              f"{_fmt_pf(s['profit_factor']):>7}{s['expectancy_pct']:>7.2f}%"
              f"{s['total_return_pct']:>8.1f}%{s['total_r']:>9.1f}"
              f"{s['max_drawdown_pct']:>7.1f}%")
    print()
    o = result.overall
    print(f"OVERALL: {o['trades']} trades, win rate {o['win_rate']:.0f}%, "
          f"PF {_fmt_pf(o['profit_factor'])}, total return {o['total_return_pct']:.1f}%, "
          f"expectancy {o['expectancy_pct']:.2f}%/trade")
    if result.ranking:
        best = result.ranking[0]
        bs = result.channel_stats[best]
        print(f"WINNER: {best} - {bs['total_return_pct']:.1f}% total return over "
              f"{bs['trades']} trades ({bs['win_rate']:.0f}% win rate, "
              f"PF {_fmt_pf(bs['profit_factor'])})")
    print()


def main() -> int:
    parser = argparse.ArgumentParser(description="MCXBot walk-forward backtest")
    parser.add_argument("--period", default=config.HISTORY_PERIOD,
                        help=f"history period to fetch (default {config.HISTORY_PERIOD})")
    parser.add_argument("--channels", default=None,
                        help="comma-separated channel subset (default: all technical)")
    parser.add_argument("--no-save", action="store_true",
                        help="print results without writing them to the DB")
    parser.add_argument("--note", default=None, help="optional label stored with the run")
    args = parser.parse_args()

    load_dotenv(config.PROJECT_ROOT / ".env")

    # honor --period for this fetch without editing config permanently
    if args.period:
        config.HISTORY_PERIOD = args.period

    warnings: list[str] = []
    provider = data_providers.get_provider(warnings)
    print(f"Fetching {config.HISTORY_PERIOD} of daily history for "
          f"{len(config.WATCHLIST)} commodities (provider: {provider.name})...")
    histories = provider.fetch_history(list(config.WATCHLIST), warnings)
    if not histories and provider.name != "YF_PROXY":
        print(f"{provider.name} returned no data - falling back to yfinance proxies...")
        provider = data_providers.YFinanceProxyProvider()
        histories = provider.fetch_history(list(config.WATCHLIST), warnings)
    if not histories:
        print("FATAL: no market data available - aborting backtest.")
        for w in warnings:
            print(f"  ! {w}")
        return 1

    channels = None
    if args.channels:
        channels = [c.strip().upper() for c in args.channels.split(",") if c.strip()]
        unknown = [c for c in channels if c not in backtest.BACKTEST_CHANNELS]
        if unknown:
            print(f"Unknown channel(s): {', '.join(unknown)}. "
                  f"Valid: {', '.join(backtest.BACKTEST_CHANNELS)}")
            return 2

    print(f"Simulating {len(channels or backtest.BACKTEST_CHANNELS)} channel(s) "
          f"over {len(histories)} commodities (walk-forward)...")
    result = backtest.run_backtest(histories, provider=provider.name, channels=channels)
    _print_ranking(result)

    if warnings:
        print("Warnings:")
        for w in warnings:
            print(f"  ! {w}")
        print()

    if not args.no_save:
        conn = db.connect()
        run_id = db.save_backtest(conn, result, note=args.note)
        conn.close()
        print(f"Saved as backtest run #{run_id} in {config.DB_PATH} "
              "(view it in the dashboard's Backtest mode).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
