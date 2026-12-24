# scripts/run_backtest.py
"""Backtest the configured strategy on cached history."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from config.settings import DATA_DIR, LOG_DIR, PROJECT_ROOT, Mt5Settings
from mt5bot.backtest import CostModel, Market, RunnerRules, metrics, run_portfolio
from mt5bot.connection import mt5_session
from mt5bot.logging_setup import setup_logging
from mt5bot.market_data import RatesCache, SymbolSpec, measure_server_offset
from mt5bot.strategy import build_strategy, config_symbols, strategy_slots


def main() -> int:
    parser = argparse.ArgumentParser(description="run a backtest")
    parser.add_argument("--years", type=float, default=3.0)
    parser.add_argument("--lots", type=float, default=None,
                        help="fixed lot size; default sizes by risk like "
                             "the live runner")
    parser.add_argument("--equity", type=float, default=10_000.0,
                        help="starting equity in account currency")
    parser.add_argument("--symbols", nargs="+", default=None,
                        help="override the symbols in config/strategy.yaml")
    parser.add_argument("--timeframe", default=None,
                        help="override the timeframe of every strategy, "
                             "e.g. H1 or M15")
    parser.add_argument("--strategies", nargs="+", default=None,
                        help="run only these of the configured strategies")
    parser.add_argument("--chart", default="backtest.png")
    args = parser.parse_args()

    log = setup_logging(LOG_DIR, "backtest")
    config = yaml.safe_load(
        (PROJECT_ROOT / "config" / "strategy.yaml").read_text(encoding="utf-8")
    )

    if args.timeframe:
        config["timeframe"] = args.timeframe
        for entry in config.get("strategies") or []:
            if isinstance(entry, dict):
                entry.pop("timeframe", None)
    slots = strategy_slots(config)
    if args.strategies:
        slots = [slot for slot in slots if slot.name in args.strategies]
        if not slots:
            log.error("none of %s is configured", args.strategies)
            return 1
    multi = len(slots) > 1
    symbols = args.symbols or config_symbols(config)
    settings = Mt5Settings.from_env()

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(args.years * 365))

    plans = []          # (slot, strategy, timeframe, htf timeframe or None)
    for slot in slots:
        strategy = build_strategy(slot.config)
        htf_tf = (strategy.config.htf_timeframe
                  if strategy.config.uses_htf else None)
        plans.append((slot, strategy, slot.config["timeframe"], htf_tf))

    frames, specs = {}, {}
    with mt5_session(settings):
        offset = measure_server_offset(symbols[0])
        cache = RatesCache(DATA_DIR, offset)
        needed = {tf for _, _, tf, htf in plans for tf in (tf, htf) if tf}
        for symbol in symbols:
            for tf in needed:
                frames[symbol, tf] = cache.update(symbol, tf, start, end)
            specs[symbol] = SymbolSpec.load(symbol)

    markets, blocked = [], pd.Series(dtype=int)
    for slot, strategy, timeframe, htf_tf in plans:
        warmup = strategy.config.warmup_bars()
        risk = slot.config.get("risk", {}).get("risk_per_trade_pct")
        for symbol in symbols:
            bars = frames[symbol, timeframe]
            htf = frames[symbol, htf_tf] if htf_tf else None
            name = f"{symbol}/{slot.name}" if multi else symbol
            if bars.empty or (htf_tf and htf.empty):
                log.error("%s: no cached data, skipped", name)
                continue
            signals = strategy.compute(bars, htf).iloc[warmup:]
            if htf_tf:
                # no entries are possible until the higher-timeframe EMA settles
                known = signals["htf_bias"].notna()
                signals = (signals[known.cummax()] if known.any()
                           else signals.iloc[:0])
            log.info("%s: discarded %d warm-up bars, %d remain",
                     name, warmup, len(signals))
            if signals.empty:
                log.error("%s: nothing left after warm-up, skipped", name)
                continue
            blocked = blocked.add(signals["block_reason"].value_counts(),
                                  fill_value=0)
            costs = CostModel.from_yaml(config,
                                        specs[symbol].value_per_point(), symbol)
            markets.append(Market(symbol, signals, costs, specs[symbol],
                                  tag=slot.tag, risk_pct=risk))

    if not markets:
        log.error("no cached data: run scripts/download.py first")
        return 1

    # Start everything together, once every market has usable signals
    common = max(m.signals.index[0] for m in markets)
    for m in markets:
        m.signals = m.signals[m.signals.index >= common]

    rules = RunnerRules.from_yaml(config)
    result, trades = run_portfolio(markets, rules,
                                   initial_equity=args.equity,
                                   fixed_lots=args.lots)
    report = metrics(result, trades)

    print("\n" + "=" * 54)
    for slot, strategy, timeframe, htf_tf in plans:
        risk = slot.config.get("risk", {}).get("risk_per_trade_pct")
        sizing = (f"{args.lots} lots fixed" if args.lots is not None
                  else f"risk {risk}%/trade")
        magic = f"  |  magic {slot.magic}" if multi else ""
        print(f"  {strategy.name}  |  {timeframe}  |  {sizing}{magic}")
        if htf_tf:
            print(f"    trend filter: {htf_tf} close vs "
                  f"EMA{strategy.config.htf_ema}")
    print(f"  {', '.join(dict.fromkeys(m.symbol for m in markets))}"
          f"  |  max {rules.max_positions} positions")
    print(f"  from {result.index[0]:%Y-%m-%d} to {result.index[-1]:%Y-%m-%d}")
    print("=" * 54)
    for key, value in report.items():
        print(f"  {key:<22}: {value}")
    print("=" * 54 + "\n")

    if not trades.empty:
        print("exits by reason")
        for reason, count in trades["exit_reason"].value_counts().items():
            print(f"  {reason:<22}: {count}")
        print()

        print("signals not executed")
        for reason, count in result.attrs["skipped"].items():
            print(f"  {reason:<22}: {count}")
        print()

        trades_path = PROJECT_ROOT / "backtest_trades.csv"
        trades.to_csv(trades_path, index=False)
        log.info("trade list written to %s", trades_path.name)

        if multi:
            print("per strategy")
            per = trades.groupby("strategy")["net_pnl"].agg(
                trades="count", net_pnl="sum",
                win_rate=lambda x: (x > 0).mean() * 100)
            for name, row in per.iterrows():
                print(f"  {name:<16} trades {row.trades:>4.0f}  "
                      f"net {row.net_pnl:>9.2f}  win {row.win_rate:5.1f}%")
            print()

        if len(markets) > 1:
            print("per symbol")
            per = trades.groupby("symbol")["net_pnl"].agg(
                trades="count", net_pnl="sum",
                win_rate=lambda x: (x > 0).mean() * 100)
            for symbol, row in per.iterrows():
                print(f"  {symbol:<10} trades {row.trades:>4.0f}  "
                      f"net {row.net_pnl:>9.2f}  win {row.win_rate:5.1f}%")
            print()

        print("bars blocked by each filter")
        for reason, count in blocked.items():
            if reason:
                print(f"  {reason:<22}: {count:.0f}")
        print()

    figure, axes = plt.subplots(2, 1, figsize=(10, 6), sharex=True,
                                gridspec_kw={"height_ratios": [2, 1]})
    axes[0].plot(result.index, result["equity"], lw=1.4)
    axes[0].set_ylabel("equity")
    axes[0].grid(alpha=0.3)

    peak = result["equity"].cummax()
    axes[1].fill_between(result.index,
                         (result["equity"] - peak) / peak * 100, 0, alpha=0.5)
    axes[1].set_ylabel("drawdown %")
    axes[1].grid(alpha=0.3)

    figure.tight_layout()
    figure.savefig(PROJECT_ROOT / args.chart, dpi=130)
    log.info("chart written to %s", args.chart)
    return 0


if __name__ == "__main__":
    sys.exit(main())
