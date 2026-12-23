# mt5bot/backtest.py
"""A bar-by-bar backtest that replays what runner.py and the EA do live.

Several symbols share one account, exactly like MultiRunner: one equity,
one daily loss limit and one position cap (the EA's InpMaxPositions).

For every timestamp the simulation follows the order of Runner.step():

1. mark equity at the open of the new bar (every symbol)
2. roll the trading day (UTC) and check the daily loss limit on the
   account equity; a breach closes everything and blocks new entries
3. for each symbol with a bar here, act on the signal of its last
   closed bar:
   - signal unchanged            -> nothing
   - halted and signal != 0      -> suppressed, last signal NOT updated
   - signal -> 0                 -> close that symbol's positions
   - signal -> +1 / -1           -> on a direct reversal close that
     symbol's positions first, then open at market with
     SL = stop_atr * ATR, TP = target_atr * ATR and a risk-based size
     (risk.position_size on the account equity), subject to the EA
     guards (max positions across the account, max lot per order)
4. let SL / TP fire inside the bar (SL first when both are touched)

Prices in MT5 bars are bids: longs open at ask and close at bid, shorts
open at bid and close at ask, so the spread is paid through prices.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from mt5bot.market_data import SymbolSpec
from mt5bot.risk import position_size


@dataclass
class CostModel:
    spread_points: float = 12.0
    commission_per_lot: float = 7.0     # charged on every fill (each side)
    slippage_points: float = 2.0        # on every market fill and stop
    swap_long_per_lot: float = -3.0     # per night
    swap_short_per_lot: float = 0.5
    value_per_point: float = 1.0

    @classmethod
    def from_yaml(cls, block: dict, value_per_point: float,
                  symbol: str | None = None) -> "CostModel":
        """Costs from config; `costs_by_symbol.<symbol>` overrides keys."""
        costs = dict(block.get("costs", {}))
        if symbol:
            costs.update(block.get("costs_by_symbol", {}).get(symbol, {}))
        return cls(
            spread_points=costs.get("spread_points", 12.0),
            commission_per_lot=costs.get("commission_per_lot", 7.0),
            slippage_points=costs.get("slippage_points", 2.0),
            swap_long_per_lot=costs.get("swap_long_per_lot", -3.0),
            swap_short_per_lot=costs.get("swap_short_per_lot", 0.5),
            value_per_point=value_per_point,
        )


@dataclass
class RunnerRules:
    """The parts of config['risk'] that the runner and the EA enforce."""

    risk_per_trade_pct: float = 0.5
    max_lot_per_order: float = 0.5
    max_positions: int = 2              # across the whole account
    daily_loss_limit_pct: float = 3.0

    @classmethod
    def from_yaml(cls, block: dict) -> "RunnerRules":
        risk = block.get("risk", {})
        return cls(
            risk_per_trade_pct=risk.get("risk_per_trade_pct", 0.5),
            max_lot_per_order=risk.get("max_lot_per_order", 0.5),
            max_positions=int(risk.get("max_positions", 2)),
            daily_loss_limit_pct=risk.get("daily_loss_limit_pct", 3.0),
        )


@dataclass
class Market:
    """One symbol's signals, costs and contract details.

    `tag` names the strategy when several trade the same symbol; each
    (symbol, tag) pair holds its own positions, like separate magic numbers.
    """

    symbol: str
    signals: pd.DataFrame          # output of strategy.compute
    costs: CostModel
    spec: SymbolSpec
    tag: str = ""
    risk_pct: float | None = None  # overrides rules.risk_per_trade_pct

    @property
    def key(self) -> str:
        return f"{self.symbol}:{self.tag}" if self.tag else self.symbol

    @property
    def point(self) -> float:
        return self.spec.point

    @property
    def spread(self) -> float:
        return self.costs.spread_points * self.point

    @property
    def slip(self) -> float:
        return self.costs.slippage_points * self.point

    def money(self, price_distance: float, lots: float) -> float:
        return (price_distance / self.point
                * self.costs.value_per_point * lots)


@dataclass(eq=False)          # compare by identity, never by fields
class _Position:
    market: Market
    side: int
    lots: float
    entry_index: int
    entry_time: pd.Timestamp
    entry_price: float
    sl: float
    tp: float
    costs: float = 0.0       # spread + slippage + commission, money
    swap: float = 0.0


@dataclass
class _Book:
    cash: float
    positions: list = field(default_factory=list)
    trades: list = field(default_factory=list)

    def floating(self, bids: dict) -> float:
        total = 0.0
        for p in self.positions:
            m = p.market
            bid = bids[m.symbol]
            exit_price = bid if p.side > 0 else bid + m.spread
            total += m.money(p.side * (exit_price - p.entry_price), p.lots)
        return total

    def equity(self, bids: dict) -> float:
        return self.cash + self.floating(bids)

    def of(self, key: str) -> list:
        """Positions of one market (symbol, or symbol:tag)."""
        return [p for p in self.positions if p.market.key == key]

    def open(self, m: Market, i: int, time: pd.Timestamp, side: int,
             lots: float, bid: float, stop_distance: float,
             target_distance: float) -> None:
        # The EA measures SL/TP from the actual fill price
        if side > 0:
            price = bid + m.spread + m.slip
        else:
            price = bid - m.slip
        sl = price - side * stop_distance
        tp = price + side * target_distance if target_distance > 0 else np.nan

        position = _Position(m, side, lots, i, time, price, sl, tp)
        commission = m.costs.commission_per_lot * lots
        position.costs = m.money(m.spread + m.slip, lots) + commission
        self.cash -= commission
        self.positions.append(position)

    def close(self, position: _Position, i: int, time: pd.Timestamp,
              price: float, reason: str, slipped: bool) -> None:
        """`price` is the fill before slippage (bid for longs, ask for shorts)."""
        m = position.market
        if slipped:
            price -= position.side * m.slip
            position.costs += m.money(m.slip, position.lots)

        commission = m.costs.commission_per_lot * position.lots
        position.costs += commission
        price_pnl = m.money(position.side * (price - position.entry_price),
                            position.lots)
        self.cash += price_pnl - commission

        # Spread and slippage live inside price_pnl; add them back for gross
        trading_costs = position.costs - 2 * commission
        self.trades.append({
            "symbol": m.symbol,
            "strategy": m.tag,
            "entry_time": position.entry_time,
            "exit_time": time,
            "side": position.side,
            "lots": position.lots,
            "entry_price": position.entry_price,
            "exit_price": price,
            "exit_reason": reason,
            "bars": i - position.entry_index,
            "gross_pnl": price_pnl + trading_costs,
            "costs": position.costs,
            "swap": position.swap,
            "net_pnl": price_pnl - 2 * commission + position.swap,
        })
        self.positions.remove(position)

    def close_symbol(self, m: Market, i: int, time: pd.Timestamp,
                     bid: float, reason: str) -> None:
        for position in self.of(m.key):
            price = bid if position.side > 0 else bid + m.spread
            self.close(position, i, time, price, reason, slipped=True)


def run_portfolio(markets: list[Market], rules: RunnerRules,
                  initial_equity: float = 10_000.0,
                  fixed_lots: float | None = None
                  ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Replay MultiRunner over several symbols sharing one account."""
    if not markets:
        raise ValueError("no markets to backtest")

    index = markets[0].signals.index
    for m in markets[1:]:
        index = index.union(m.signals.index)
    index = index.sort_values()
    dates = index.normalize()

    columns = ["open", "high", "low", "close", "signal",
               "stop_price", "target_price"]
    arrays = {}
    keys = [m.key for m in markets]
    if len(set(keys)) != len(keys):
        raise ValueError("two markets share a symbol and tag")
    for m in markets:
        frame = m.signals[columns].copy()
        # An entry needs a fresh signal: the bar where the strategy changed
        # its mind. A position already running is never joined late, the
        # same rule the runner applies after a restart.
        sig = frame["signal"]
        frame["fresh"] = (sig.ne(sig.shift(1)) & sig.shift(1).notna()
                          ).astype(float)
        frame = frame.reindex(index)
        arrays[m.key] = {c: frame[c].to_numpy(dtype=float)
                         for c in columns + ["fresh"]}

    book = _Book(cash=initial_equity)
    equity_curve = np.full(len(index), initial_equity, dtype=float)
    open_count = np.zeros(len(index), dtype=int)
    halted_flags = np.zeros(len(index), dtype=bool)

    # Per-symbol memory: last closed bar and the runner's last_signal
    last_row = {m.key: None for m in markets}
    last_close = {m.symbol: np.nan for m in markets}     # prices: per symbol
    last_signal = {m.key: 0 for m in markets}

    day_key = None
    day_start_equity = initial_equity
    halted = False
    skipped = {"position_limit": 0, "size_zero": 0, "halted": 0,
               "joined_late": 0}

    def marks(prices: dict) -> dict:
        """A price for every symbol that has an open position."""
        return {p.market.symbol: prices[p.market.symbol]
                for p in book.positions}

    for i in range(len(index)):
        time = index[i]
        has_bar = {m.key: math.isfinite(arrays[m.key]["open"][i])
                   for m in markets}

        # --- Swap for every position carried over midnight
        if i > 0:
            nights = (dates[i] - dates[i - 1]).days
            if nights > 0:
                for p in book.positions:
                    c = p.market.costs
                    rate = (c.swap_long_per_lot if p.side > 0
                            else c.swap_short_per_lot)
                    amount = rate * nights * p.lots
                    p.swap += amount
                    book.cash += amount

        # --- 1-2. Mark at the open, roll the day, check the daily loss
        open_prices = dict(last_close)
        for m in markets:
            if has_bar[m.key]:
                open_prices[m.symbol] = arrays[m.key]["open"][i]
        equity_now = book.equity(marks(open_prices))
        if dates[i] != day_key:
            day_key = dates[i]
            day_start_equity = equity_now
            halted = False

        if not halted and day_start_equity > 0:
            drop = (day_start_equity - equity_now) / day_start_equity * 100
            if drop >= rules.daily_loss_limit_pct:
                halted = True
                for m in markets:
                    book.close_symbol(m, i, time, open_prices[m.symbol],
                                      "daily_loss")

        # --- 3. Each symbol acts on the bar that just closed
        for m in markets:
            if not has_bar[m.key]:
                continue
            a = arrays[m.key]
            o = a["open"][i]
            row = last_row[m.key]
            last_row[m.key] = i
            if row is None or not math.isfinite(a["signal"][row]):
                continue

            desired = int(a["signal"][row])
            previous = last_signal[m.key]
            if desired == previous:
                continue
            if halted and desired != 0:
                skipped["halted"] += 1          # last_signal stays as it was
                continue

            if desired == 0:
                book.close_symbol(m, i, time, o, "signal")
            else:
                if previous != 0:
                    book.close_symbol(m, i, time, o, "reverse")

            if desired != 0 and a["fresh"][row] <= 0:
                skipped["joined_late"] += 1     # wait for the next signal
            elif desired != 0:
                close_prev = a["close"][row]
                stop_distance = abs(close_prev - a["stop_price"][row])
                target = a["target_price"][row]
                target_distance = (abs(target - close_prev)
                                   if math.isfinite(target) else 0.0)
                lots = 0.0
                if math.isfinite(stop_distance) and stop_distance > 0:
                    if fixed_lots is not None:
                        lots = m.spec.normalize_volume(fixed_lots)
                    else:
                        lots = position_size(
                            m.spec, book.equity(marks(open_prices)),
                            (rules.risk_per_trade_pct if m.risk_pct is None
                             else m.risk_pct), stop_distance,
                            max_lots=rules.max_lot_per_order,
                        )
                if lots <= 0 or lots > rules.max_lot_per_order + 1e-9:
                    skipped["size_zero"] += 1
                elif len(book.positions) >= rules.max_positions:
                    skipped["position_limit"] += 1
                else:
                    book.open(m, i, time, desired, lots, o,
                              stop_distance, target_distance)
            last_signal[m.key] = desired

        # --- 4. Stops and targets inside the bar (SL wins a tie)
        for p in list(book.positions):
            m = p.market
            if not has_bar[m.key]:
                continue
            a = arrays[m.key]
            o, h, l = a["open"][i], a["high"][i], a["low"][i]
            if p.side > 0:                      # long closes at bid
                if l <= p.sl:
                    book.close(p, i, time, min(o, p.sl), "sl", slipped=True)
                elif math.isfinite(p.tp) and h >= p.tp:
                    book.close(p, i, time, max(o, p.tp), "tp", slipped=False)
            else:                               # short closes at ask
                ask_o, ask_h, ask_l = o + m.spread, h + m.spread, l + m.spread
                if ask_h >= p.sl:
                    book.close(p, i, time, max(ask_o, p.sl), "sl",
                               slipped=True)
                elif math.isfinite(p.tp) and ask_l <= p.tp:
                    book.close(p, i, time, min(ask_o, p.tp), "tp",
                               slipped=False)

        for m in markets:
            if has_bar[m.key]:
                last_close[m.symbol] = arrays[m.key]["close"][i]
        equity_curve[i] = book.equity(marks(last_close))
        open_count[i] = len(book.positions)
        halted_flags[i] = halted

    for m in markets:
        if book.of(m.key):
            book.close_symbol(m, len(index) - 1, index[-1],
                              last_close[m.symbol], "end_of_data")
    equity_curve[-1] = book.cash

    out = pd.DataFrame(index=index)
    out["equity"] = equity_curve
    out["net_pnl"] = out["equity"].diff().fillna(0.0)
    out["returns"] = out["equity"].pct_change().fillna(0.0)
    out["open_positions"] = open_count
    out["halted"] = halted_flags
    out.attrs["skipped"] = skipped

    return out, pd.DataFrame(book.trades)


def run_backtest(df: pd.DataFrame, costs: CostModel, spec: SymbolSpec,
                 rules: RunnerRules, initial_equity: float = 10_000.0,
                 fixed_lots: float | None = None
                 ) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Single-symbol convenience wrapper around run_portfolio."""
    return run_portfolio([Market(spec.name, df, costs, spec)], rules,
                         initial_equity, fixed_lots)


def metrics(result: pd.DataFrame, trades: pd.DataFrame,
            bars_per_year: float | None = None) -> dict:
    """The report card: return, risk and trading behaviour.

    Years come from the calendar span of the data, so the figures are
    right for any timeframe (H1, H4, ...).
    """
    equity = result["equity"]
    returns = result["returns"]

    if equity.empty or equity.iloc[0] <= 0:
        return {}

    span_days = (result.index[-1] - result.index[0]).total_seconds() / 86400
    years = span_days / 365.25
    if bars_per_year is None:
        bars_per_year = len(returns) / years if years > 0 else 252 * 24

    total_return = equity.iloc[-1] / equity.iloc[0] - 1.0
    cagr = ((equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1.0
            if years > 0 else np.nan)

    volatility = returns.std() * np.sqrt(bars_per_year)
    sharpe = (returns.mean() * bars_per_year / volatility
              if volatility > 0 else np.nan)

    peak = equity.cummax()
    drawdown = (equity - peak) / peak

    report = {
        "total_return_pct": round(total_return * 100, 2),
        "cagr_pct": round(cagr * 100, 2) if np.isfinite(cagr) else None,
        "sharpe": round(sharpe, 3) if np.isfinite(sharpe) else None,
        "max_drawdown_pct": round(drawdown.min() * 100, 2),
        "final_equity": round(float(equity.iloc[-1]), 2),
    }

    if not trades.empty:
        pnl = trades["net_pnl"]
        wins, losses = pnl[pnl > 0], pnl[pnl < 0]
        report.update({
            "trades": len(trades),
            "win_rate_pct": round(float((pnl > 0).mean() * 100), 2),
            "expectancy": round(float(pnl.mean()), 3),
            "profit_factor": (round(float(wins.sum() / abs(losses.sum())), 3)
                              if len(losses) and losses.sum() != 0 else None),
            "average_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
            "average_loss": (round(float(losses.mean()), 2)
                             if len(losses) else 0.0),
            "gross_pnl": round(float(trades["gross_pnl"].sum()), 2),
            "total_costs": round(float(trades["costs"].sum()), 2),
            "total_swap": round(float(trades["swap"].sum()), 2),
            "average_lots": round(float(trades["lots"].mean()), 3),
        })

    return report
