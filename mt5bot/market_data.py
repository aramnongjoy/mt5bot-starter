# mt5bot/market_data.py
"""Symbol specifications, price history and the on-disk cache."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import MetaTrader5 as mt5
import pandas as pd

from mt5bot.connection import Mt5Error, last_error

log = logging.getLogger(__name__)

TIMEFRAMES = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
}


def ensure_symbol(symbol: str) -> None:
    """Make sure the symbol exists and is visible in Market Watch."""
    info = mt5.symbol_info(symbol)
    if info is None:
        raise Mt5Error(f"symbol {symbol} does not exist on this server")
    if not info.visible and not mt5.symbol_select(symbol, True):
        raise Mt5Error(f"cannot add {symbol} to Market Watch: {last_error()}")


def _tick_value(info) -> float:
    """Account currency per tick per lot, with fallbacks.

    The terminal sometimes reports trade_tick_value as 0 (seen on Exness
    cent accounts after a restart) while the other sources stay correct.
    """
    if info.trade_tick_value > 0:
        return info.trade_tick_value
    if info.trade_tick_value_profit > 0:
        log.warning("%s: trade_tick_value is 0; using trade_tick_value_profit",
                    info.name)
        return info.trade_tick_value_profit

    tick = mt5.symbol_info_tick(info.name)
    price = (tick.ask if tick else 0.0) or info.ask or info.bid
    if price > 0 and info.trade_tick_size > 0:
        profit = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, info.name, 1.0,
                                       price, price + info.trade_tick_size)
        if profit and profit > 0:
            log.warning("%s: tick value from the server is 0; "
                        "using order_calc_profit", info.name)
            return profit

    log.error("%s: cannot determine tick value", info.name)
    return 0.0


@dataclass(frozen=True)
class SymbolSpec:
    """Contract details read from the server, never assumed."""

    name: str
    digits: int
    point: float
    contract_size: float
    tick_value: float
    tick_size: float
    volume_min: float
    volume_max: float
    volume_step: float
    stops_level: int
    filling_mask: int

    @classmethod
    def load(cls, symbol: str) -> "SymbolSpec":
        ensure_symbol(symbol)
        info = mt5.symbol_info(symbol)
        return cls(
            name=info.name,
            digits=info.digits,
            point=info.point,
            contract_size=info.trade_contract_size,
            tick_value=_tick_value(info),
            tick_size=info.trade_tick_size,
            volume_min=info.volume_min,
            volume_max=info.volume_max,
            volume_step=info.volume_step,
            stops_level=info.trade_stops_level,
            filling_mask=info.filling_mode,
        )

    def value_per_point(self) -> float:
        """Account currency per point of movement, per one lot."""
        if self.tick_size <= 0:
            return 0.0
        return self.tick_value * (self.point / self.tick_size)

    def normalize_price(self, price: float) -> float:
        return round(price, self.digits)

    def normalize_volume(self, volume: float) -> float:
        """Round DOWN to a valid step so risk is never exceeded."""
        if self.volume_step <= 0:
            return volume
        steps = math.floor(volume / self.volume_step + 1e-9)
        value = steps * self.volume_step
        value = min(value, self.volume_max)
        return round(value, 2)

    def min_stop_distance(self) -> float:
        return (self.stops_level + 1) * self.point


def measure_server_offset(symbol: str = "EURUSD") -> float:
    """Hours between broker server time and real UTC, snapped to a half.

    The newest quote across Market Watch stands in for the server clock.
    One symbol alone is not enough: when its market is closed (weekends,
    holidays) its last tick is hours old and reads as a large negative
    offset. A 24/7 symbol such as crypto in Market Watch keeps this right.
    """
    ensure_symbol(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise Mt5Error(f"no tick for {symbol}: {last_error()}")

    latest_time, latest_name = tick.time, symbol
    for info in mt5.symbols_get() or ():
        if info.visible and info.time > latest_time:
            latest_time, latest_name = info.time, info.name

    if latest_name != symbol:
        log.info("%s has a stale quote; using %s to read the server clock",
                 symbol, latest_name)

    server_time = datetime.fromtimestamp(latest_time, tz=timezone.utc)
    offset_hours = (server_time - datetime.now(timezone.utc)).total_seconds()
    return round(offset_hours / 3600.0 * 2) / 2


def _to_frame(rates, offset_hours: float) -> pd.DataFrame:
    frame = pd.DataFrame(rates)
    frame["time"] = pd.to_datetime(frame["time"], unit="s")
    frame["time"] = (
        frame["time"].dt.tz_localize(timezone.utc)
        - pd.Timedelta(hours=offset_hours)
    )
    frame = frame.set_index("time").sort_index()
    frame.index.name = "time"
    return frame


def latest_bars(symbol: str, timeframe: str, count: int,
                offset_hours: float = 0.0) -> pd.DataFrame:
    """The most recent `count` bars, newest last."""
    ensure_symbol(symbol)
    rates = mt5.copy_rates_from_pos(symbol, TIMEFRAMES[timeframe], 0, count)
    if rates is None or len(rates) == 0:
        raise Mt5Error(
            f"copy_rates_from_pos({symbol},{timeframe}): {last_error()}"
        )
    return _to_frame(rates, offset_hours)


def bars_between(symbol: str, timeframe: str, start: datetime,
                 end: datetime, offset_hours: float = 0.0) -> pd.DataFrame:
    """Every bar in a window, requested in server time."""
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must carry a timezone")

    ensure_symbol(symbol)
    shift = pd.Timedelta(hours=offset_hours)
    server_start = (pd.Timestamp(start).tz_convert("UTC") + shift)
    server_end = (pd.Timestamp(end).tz_convert("UTC") + shift)

    rates = mt5.copy_rates_range(
        symbol, TIMEFRAMES[timeframe],
        server_start.to_pydatetime().replace(tzinfo=None),
        server_end.to_pydatetime().replace(tzinfo=None),
    )
    if rates is None:
        raise Mt5Error(f"copy_rates_range failed: {last_error()}")
    if len(rates) == 0:
        return pd.DataFrame()
    return _to_frame(rates, offset_hours)


def download_history(symbol: str, timeframe: str, start: datetime,
                     end: datetime, offset_hours: float = 0.0,
                     chunk_days: int = 60) -> pd.DataFrame:
    """Fetch a long window in pieces, then stitch it back together."""
    frames: list[pd.DataFrame] = []
    cursor = start

    while cursor < end:
        chunk_end = min(cursor + timedelta(days=chunk_days), end)
        try:
            chunk = bars_between(symbol, timeframe, cursor, chunk_end,
                                 offset_hours)
        except Mt5Error as exc:
            log.warning("chunk %s..%s failed: %s",
                        cursor.date(), chunk_end.date(), exc)
            chunk = pd.DataFrame()

        if not chunk.empty:
            frames.append(chunk)
            log.info("%s %s %s..%s -> %d bars", symbol, timeframe,
                     cursor.date(), chunk_end.date(), len(chunk))
        cursor = chunk_end

    if not frames:
        return pd.DataFrame()

    combined = pd.concat(frames)
    return combined[~combined.index.duplicated(keep="first")].sort_index()


class RatesCache:
    """Parquet cache that only downloads the part it does not have."""

    def __init__(self, root: Path, offset_hours: float = 0.0):
        self.root = root
        self.offset_hours = offset_hours
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, symbol: str, timeframe: str) -> Path:
        folder = self.root / symbol
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{timeframe}.parquet"

    def load(self, symbol: str, timeframe: str) -> pd.DataFrame:
        path = self._path(symbol, timeframe)
        return pd.read_parquet(path) if path.exists() else pd.DataFrame()

    def update(self, symbol: str, timeframe: str, start: datetime,
               end: datetime | None = None) -> pd.DataFrame:
        end = end or datetime.now(timezone.utc)
        cached = self.load(symbol, timeframe)

        if cached.empty:
            fetch_from = start
        elif cached.index[-1] >= end:
            return cached.loc[start:end]
        else:
            # Re-fetch the last bar: it may have been incomplete when saved
            fetch_from = cached.index[-1].to_pydatetime()

        fresh = download_history(symbol, timeframe, fetch_from, end,
                                 self.offset_hours)

        if fresh.empty:
            return cached.loc[start:end] if not cached.empty else cached

        combined = pd.concat([cached, fresh]) if not cached.empty else fresh
        combined = combined[~combined.index.duplicated(keep="last")]
        combined = combined.sort_index()
        combined.to_parquet(self._path(symbol, timeframe), compression="zstd")

        log.info("cache %s %s now holds %d bars up to %s",
                 symbol, timeframe, len(combined), combined.index[-1])
        return combined.loc[start:end]
