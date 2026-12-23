# mt5bot/indicators.py
"""Indicators whose values match what MetaTrader 5 computes."""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    """EMA seeded with a simple average, the way MT5 does it.

    pandas seeds with the first observation instead, which makes the two
    disagree for the first few dozen bars. Matching MT5 here is what
    keeps a backtest consistent with what the EA will see live.
    """
    alpha = 2.0 / (period + 1.0)
    values = series.to_numpy(dtype=float)
    out = np.full(len(values), np.nan)

    if len(values) < period:
        return pd.Series(out, index=series.index)

    out[period - 1] = values[:period].mean()
    for i in range(period, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]

    return pd.Series(out, index=series.index, name=f"ema{period}")


def wilder(series: pd.Series, period: int) -> pd.Series:
    """Wilder's smoothing, used by ATR, RSI, ADX and the DI lines."""
    return series.ewm(alpha=1.0 / period, adjust=False).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    previous_close = df["close"].shift(1)
    return pd.concat([
        df["high"] - df["low"],
        (df["high"] - previous_close).abs(),
        (df["low"] - previous_close).abs(),
    ], axis=1).max(axis=1)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return wilder(true_range(df), period).rename(f"atr{period}")


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average Directional Index: how strong the trend is, not which way."""
    up_move = df["high"].diff()
    down_move = -df["low"].diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0),
                        down_move, 0.0)

    atr_value = wilder(true_range(df), period)
    plus_di = 100.0 * wilder(pd.Series(plus_dm, index=df.index),
                             period) / atr_value
    minus_di = 100.0 * wilder(pd.Series(minus_dm, index=df.index),
                              period) / atr_value

    total = (plus_di + minus_di).replace(0.0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / total
    return wilder(dx, period).rename(f"adx{period}")


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = wilder(delta.clip(lower=0.0), period)
    loss = wilder(-delta.clip(upper=0.0), period)
    rs = gain / loss.replace(0.0, np.nan)
    return (100.0 - 100.0 / (1.0 + rs)).rename(f"rsi{period}")
