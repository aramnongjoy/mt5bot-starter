# mt5bot/strategy.py
"""The trading rules: price in, desired position out."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from mt5bot.indicators import adx, atr, ema


TIMEFRAME_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30,
                     "H1": 60, "H4": 240, "D1": 1440}


def config_symbols(block: dict) -> list[str]:
    """The symbols to trade: `symbols: [...]`, or the older `symbol: X`."""
    symbols = block.get("symbols") or [block["symbol"]]
    if isinstance(symbols, str):
        symbols = [symbols]
    return list(dict.fromkeys(symbols))     # keep order, drop duplicates


@dataclass
class StrategyConfig:
    ema_fast: int = 20
    ema_slow: int = 60
    ema_trend: int = 200
    adx_period: int = 14
    atr_period: int = 14
    adx_floor: float = 22.0
    vol_min_ratio: float = 0.6
    vol_max_ratio: float = 2.5
    max_spread_multiple: float = 2.0
    session_start_utc: int = 6
    session_end_utc: int = 20
    stop_atr: float = 2.0
    target_atr: float = 4.0
    timeframe: str = "H4"
    htf_timeframe: str = "D1"     # higher timeframe for the trend filter
    htf_ema: int = 0              # 0 turns the higher-timeframe filter off

    @classmethod
    def from_yaml(cls, block: dict) -> "StrategyConfig":
        indicators = block.get("indicators", {})
        filters = block.get("filters", {})
        risk = block.get("risk", {})
        return cls(
            ema_fast=indicators.get("ema_fast", 20),
            ema_slow=indicators.get("ema_slow", 60),
            ema_trend=indicators.get("ema_trend", 200),
            adx_period=indicators.get("adx_period", 14),
            atr_period=indicators.get("atr_period", 14),
            adx_floor=filters.get("adx_floor", 22.0),
            vol_min_ratio=filters.get("vol_min_ratio", 0.6),
            vol_max_ratio=filters.get("vol_max_ratio", 2.5),
            max_spread_multiple=filters.get("max_spread_multiple", 2.0),
            session_start_utc=filters.get("session_start_utc", 6),
            session_end_utc=filters.get("session_end_utc", 20),
            stop_atr=risk.get("stop_atr", 2.0),
            target_atr=risk.get("target_atr", 4.0),
            timeframe=block.get("timeframe", "H4"),
            htf_timeframe=filters.get("htf_timeframe", "D1"),
            htf_ema=int(filters.get("htf_ema", 0) or 0),
        )

    @property
    def uses_htf(self) -> bool:
        return self.htf_ema > 0

    def htf_bars_needed(self) -> int:
        """Higher-timeframe bars to load so its EMA has settled."""
        return self.htf_ema * 2 + 50 if self.uses_htf else 0

    def warmup_bars(self) -> int:
        """Bars to discard before any value can be trusted."""
        return max(self.ema_trend, self.adx_period * 4) * 2


def higher_timeframe_bias(df: pd.DataFrame, htf: pd.DataFrame, period: int,
                          timeframe: str, htf_timeframe: str) -> pd.Series:
    """+1 / -1 from the higher timeframe for each bar of `df`, NaN if unknown.

    +1 when the last closed higher-timeframe bar closed above its EMA. A
    higher-timeframe bar only counts once it has closed, judged at the close
    of the bar in `df`, so the forming D1 bar is never used.
    """
    close = htf["close"]
    bias = np.sign(close - ema(close, period))
    bias.iloc[:period * 2] = np.nan                    # EMA still settling
    known_at = htf.index + pd.Timedelta(minutes=TIMEFRAME_MINUTES[htf_timeframe])
    decided_at = df.index + pd.Timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
    aligned = pd.merge_asof(
        pd.DataFrame({"t": decided_at}),
        pd.DataFrame({"t": known_at, "bias": bias.to_numpy()}),
        on="t", direction="backward")
    return pd.Series(aligned["bias"].to_numpy(), index=df.index,
                     name="htf_bias")


def _require_htf(cfg, htf) -> None:
    if htf is None or htf.empty:
        raise ValueError(f"htf_ema is set but no {cfg.htf_timeframe} "
                         "bars were given")


class TrendStrategy:
    """An EMA cross, filtered so it only fires in a usable market.

    Contract: the signal on bar T uses data up to and including T, and is
    executed at the OPEN of bar T+1. Nothing here may look forward.
    """

    name = "trend_ema_cross"

    def __init__(self, config: StrategyConfig):
        self.config = config

    def compute(self, df: pd.DataFrame,
                htf: pd.DataFrame | None = None) -> pd.DataFrame:
        """`htf` holds higher-timeframe bars; required when htf_ema > 0."""
        cfg = self.config
        out = df.copy()

        out["ema_fast"] = ema(out["close"], cfg.ema_fast)
        out["ema_slow"] = ema(out["close"], cfg.ema_slow)
        out["ema_trend"] = ema(out["close"], cfg.ema_trend)
        out["atr"] = atr(out, cfg.atr_period)
        out["adx"] = adx(out, cfg.adx_period)

        # --- Events: the bar on which the lines actually cross
        above = out["ema_fast"] > out["ema_slow"]
        previous = above.shift(1, fill_value=False)
        cross_up = above & ~previous
        cross_down = ~above & previous

        # --- Filters, each one a reason not to trade
        out["atr_reference"] = out["atr"].rolling(100, min_periods=30).median()
        vol_ratio = out["atr"] / out["atr_reference"]
        volatility_ok = ((vol_ratio >= cfg.vol_min_ratio)
                         & (vol_ratio <= cfg.vol_max_ratio))

        trending = out["adx"] >= cfg.adx_floor

        if "spread" in out.columns:
            typical = out["spread"].rolling(200, min_periods=40).median()
            spread_ok = out["spread"] <= typical * cfg.max_spread_multiple
            spread_ok = spread_ok.fillna(True)
        else:
            spread_ok = pd.Series(True, index=out.index)

        hours = out.index.hour
        if cfg.session_start_utc <= cfg.session_end_utc:
            in_session = ((hours >= cfg.session_start_utc)
                          & (hours < cfg.session_end_utc))
        else:
            in_session = ((hours >= cfg.session_start_utc)
                          | (hours < cfg.session_end_utc))
        session_ok = pd.Series(in_session, index=out.index)

        allowed = trending & volatility_ok & spread_ok & session_ok

        enter_long = cross_up & allowed & (out["close"] > out["ema_trend"])
        enter_short = cross_down & allowed & (out["close"] < out["ema_trend"])

        if cfg.uses_htf:
            _require_htf(cfg, htf)
            out["htf_bias"] = higher_timeframe_bias(
                out, htf, cfg.htf_ema, cfg.timeframe, cfg.htf_timeframe)
            enter_long &= out["htf_bias"] > 0       # NaN compares False
            enter_short &= out["htf_bias"] < 0

        # --- Exits are deliberately unfiltered: getting out must always work
        exit_long = cross_down
        exit_short = cross_up

        out["signal"] = self._hold(enter_long, enter_short,
                                   exit_long, exit_short)

        long_side = out["signal"] > 0
        short_side = out["signal"] < 0

        out["stop_price"] = np.where(
            long_side, out["close"] - cfg.stop_atr * out["atr"],
            np.where(short_side,
                     out["close"] + cfg.stop_atr * out["atr"], np.nan),
        )
        out["target_price"] = np.where(
            long_side, out["close"] + cfg.target_atr * out["atr"],
            np.where(short_side,
                     out["close"] - cfg.target_atr * out["atr"], np.nan),
        )

        # --- Why a bar did not trade, for the log and for later analysis
        out["block_reason"] = np.where(
            ~trending, "adx_low",
            np.where(~volatility_ok, "volatility",
                     np.where(~spread_ok, "spread",
                              np.where(~session_ok, "session", ""))),
        )

        return out

    @staticmethod
    def _hold(enter_long: pd.Series, enter_short: pd.Series,
              exit_long: pd.Series, exit_short: pd.Series) -> pd.Series:
        """Turn entry and exit events into the position actually held."""
        position = np.zeros(len(enter_long), dtype=int)
        state = 0

        el = enter_long.to_numpy()
        es = enter_short.to_numpy()
        xl = exit_long.to_numpy()
        xs = exit_short.to_numpy()

        for i in range(len(position)):
            if state > 0 and xl[i]:
                state = 0
            elif state < 0 and xs[i]:
                state = 0

            if state == 0:
                if el[i]:
                    state = 1
                elif es[i]:
                    state = -1

            position[i] = state

        return pd.Series(position, index=enter_long.index, name="signal")


# ======================================================================
# Smart Money Concepts, written as fixed rules
# ======================================================================
@dataclass
class SmcConfig:
    swing_length: int = 3          # bars each side that confirm a swing
    ob_max_age: int = 60           # bars an order block stays valid
    sl_buffer_atr: float = 0.2     # stop this far beyond the order block
    min_stop_atr: float = 0.5      # widen stops narrower than this
    max_stop_atr: float = 4.0      # skip setups with a wider stop
    target_mode: str = "rr"        # "rr" or "liquidity" (last opposite swing)
    target_rr: float = 2.0         # reward/risk; also the floor for "liquidity"
    exit_on_choch: bool = True     # close when structure flips against us
    zone_type: str = "ob"          # "ob" order block, "fvg" fair value gap
    fvg_pick: str = "last"         # "last" (nearest the break) or "largest"
    fvg_min_atr: float = 0.1       # ignore gaps smaller than this x ATR
    stop_at: str = "zone"          # "zone" edge, or "swing" the move left from
    entry_mode: str = "retest"     # "retest" a zone, or "sweep" of liquidity
    sweep_confirm: str = "close"   # "close": the sweep bar closes back inside;
                                   # "choch": then a close past the inner swing
    sweep_window: int = 20         # bars a sweep may wait for its choch
    atr_period: int = 14
    timeframe: str = "H4"
    htf_timeframe: str = "D1"
    htf_ema: int = 0

    @classmethod
    def from_yaml(cls, block: dict) -> "SmcConfig":
        smc = block.get("smc", {})
        filters = block.get("filters", {})
        indicators = block.get("indicators", {})
        return cls(
            swing_length=int(smc.get("swing_length", 3)),
            ob_max_age=int(smc.get("ob_max_age", 60)),
            sl_buffer_atr=float(smc.get("sl_buffer_atr", 0.2)),
            min_stop_atr=float(smc.get("min_stop_atr", 0.5)),
            max_stop_atr=float(smc.get("max_stop_atr", 4.0)),
            target_mode=str(smc.get("target_mode", "rr")),
            target_rr=float(smc.get("target_rr", 2.0)),
            exit_on_choch=bool(smc.get("exit_on_choch", True)),
            zone_type=str(smc.get("zone_type", "ob")),
            fvg_pick=str(smc.get("fvg_pick", "last")),
            fvg_min_atr=float(smc.get("fvg_min_atr", 0.1)),
            stop_at=str(smc.get("stop_at", "zone")),
            entry_mode=str(smc.get("entry_mode", "retest")),
            sweep_confirm=str(smc.get("sweep_confirm", "close")),
            sweep_window=int(smc.get("sweep_window", 20)),
            atr_period=indicators.get("atr_period", 14),
            timeframe=block.get("timeframe", "H4"),
            htf_timeframe=filters.get("htf_timeframe", "D1"),
            # smc.htf_ema overrides filters.htf_ema for this strategy only
            htf_ema=int(smc.get("htf_ema", filters.get("htf_ema", 0)) or 0),
        )

    @property
    def uses_htf(self) -> bool:
        return self.htf_ema > 0

    def htf_bars_needed(self) -> int:
        return self.htf_ema * 2 + 50 if self.uses_htf else 0

    def warmup_bars(self) -> int:
        return max(100, self.atr_period * 4)


class SmcStrategy:
    """Market structure, order blocks and retests.

    1. Swing highs/lows are fractals, known only `swing_length` bars later.
    2. A close above the last swing high is a bullish break of structure
       (a CHoCH when the structure was bearish). The zone it leaves is
       either the last down candle between the swing low and the break
       (order block) or a three-candle fair value gap inside that move.
    3. When price comes back into that block and a bar closes above the
       block's low, go long at the next open. One try per block.
    4. Stop below the block or the swing low (plus a buffer), target at a fixed R multiple or
       at the last swing high. A close through the block kills it.
    5. Exit on stop, target, or a bearish CHoCH. Shorts mirror all of this.

    With entry_mode "sweep" steps 3-4 change: a bar that trades below the
    latest swing low but closes back above it is a sweep of the liquidity
    resting there. Go long when that bar closes ("close"), or once a later
    bar closes above the high between the swing and the sweep ("choch").
    The stop goes below the lowest point of the sweep.

    The position is tracked here too (entry at the next open, stop and
    target from there) so the signal goes back to 0 after a stop or a
    target, which is what lets the next block trade.
    """

    name = "smc"

    def __init__(self, config: SmcConfig):
        self.config = config

    def compute(self, df: pd.DataFrame,
                htf: pd.DataFrame | None = None) -> pd.DataFrame:
        cfg = self.config
        out = df.copy()
        out["atr"] = atr(out, cfg.atr_period)

        if cfg.uses_htf:
            _require_htf(cfg, htf)
            out["htf_bias"] = higher_timeframe_bias(
                out, htf, cfg.htf_ema, cfg.timeframe, cfg.htf_timeframe)
            bias = out["htf_bias"].to_numpy()
        else:
            bias = np.full(len(out), np.nan)

        o = out["open"].to_numpy()
        h = out["high"].to_numpy()
        l = out["low"].to_numpy()
        c = out["close"].to_numpy()
        a = out["atr"].to_numpy()
        n, k = len(out), cfg.swing_length

        signal = np.zeros(n, dtype=int)
        stop_px = np.full(n, np.nan)
        target_px = np.full(n, np.nan)
        structure = np.zeros(n, dtype=int)
        reason = np.full(n, "", dtype=object)

        swing_hi = swing_lo = np.nan          # latest confirmed swings
        swing_hi_i = swing_lo_i = -1
        hi_broken = lo_broken = True
        trend = 0
        bull_ob = bear_ob = None      # [bottom, top, born, used, swing]
        hi_swept = lo_swept = True
        bull_sweep = bear_sweep = None    # [extreme, born, choch level]

        pos = 0                               # position held after bar i
        pending = None                        # (side, stop_dist, target_dist)
        sl = tp = np.nan

        for i in range(n):
            # --- a. fill an entry decided on the previous bar at this open
            if pending is not None:
                side, sd, td = pending
                sl = o[i] - side * sd
                tp = o[i] + side * td if td > 0 else np.nan
                pending = None

            # --- b. stop or target inside this bar (stop wins a tie)
            if pos > 0 and (l[i] <= sl or (np.isfinite(tp) and h[i] >= tp)):
                pos = 0
            elif pos < 0 and (h[i] >= sl or (np.isfinite(tp) and l[i] <= tp)):
                pos = 0

            # --- c. a swing centred k bars back is now confirmed
            j = i - k
            if j >= k:
                if h[j] == h[j - k:j + k + 1].max() and h[j] > h[j - k:j].max():
                    swing_hi, swing_hi_i, hi_broken = h[j], j, False
                    hi_swept = False
                if l[j] == l[j - k:j + k + 1].min() and l[j] < l[j - k:j].min():
                    swing_lo, swing_lo_i, lo_broken = l[j], j, False
                    lo_swept = False

            # --- d. break of structure on a close
            choch_against = False
            if not hi_broken and c[i] > swing_hi:
                hi_broken = True
                choch_against = trend < 0 and pos < 0
                trend = 1
                bull_ob = self._zone(o, h, l, c, a, swing_lo_i, i, +1)
            if not lo_broken and c[i] < swing_lo:
                lo_broken = True
                choch_against = choch_against or (trend > 0 and pos > 0)
                trend = -1
                bear_ob = self._zone(o, h, l, c, a, swing_hi_i, i, -1)
            structure[i] = trend

            if cfg.exit_on_choch and choch_against:
                pos = 0

            # --- e. blocks die when price closes through them or ages out
            if bull_ob and (c[i] < bull_ob[0] or i - bull_ob[2] > cfg.ob_max_age):
                bull_ob = None
            if bear_ob and (c[i] > bear_ob[1] or i - bear_ob[2] > cfg.ob_max_age):
                bear_ob = None

            # --- f. liquidity sweeps: a wick through the latest swing that
            #        closes back inside
            if cfg.entry_mode == "sweep":
                if not lo_swept and not lo_broken and l[i] < swing_lo < c[i]:
                    lo_swept = True
                    inner = h[swing_lo_i + 1:i + 1]
                    bull_sweep = [l[i], i, inner.max()]
                if not hi_swept and not hi_broken and h[i] > swing_hi > c[i]:
                    hi_swept = True
                    inner = l[swing_hi_i + 1:i + 1]
                    bear_sweep = [h[i], i, inner.min()]
                if bull_sweep and i > bull_sweep[1]:
                    if (c[i] < bull_sweep[0]
                            or i - bull_sweep[1] > cfg.sweep_window):
                        bull_sweep = None
                    else:
                        bull_sweep[0] = min(bull_sweep[0], l[i])
                if bear_sweep and i > bear_sweep[1]:
                    if (c[i] > bear_sweep[0]
                            or i - bear_sweep[1] > cfg.sweep_window):
                        bear_sweep = None
                    else:
                        bear_sweep[0] = max(bear_sweep[0], h[i])

            # --- g. collect setups as (side, level the stop goes beyond)
            setups = []
            if pos == 0 and cfg.entry_mode == "sweep":
                for side, sw in ((1, bull_sweep), (-1, bear_sweep)):
                    if sw is None:
                        continue
                    if cfg.sweep_confirm == "close":
                        fire = i == sw[1]
                    else:
                        fire = i > sw[1] and (c[i] - sw[2]) * side > 0
                    if fire:
                        setups.append((side, sw[0]))
                        if side > 0:
                            bull_sweep = None
                        else:
                            bear_sweep = None
            elif pos == 0:
                for side, ob in ((1, bull_ob), (-1, bear_ob)):
                    if ob is None or ob[3] or trend != side or i <= ob[2]:
                        continue
                    bottom, top = ob[0], ob[1]
                    touched = (l[i] <= top) if side > 0 else (h[i] >= bottom)
                    held = (c[i] > bottom) if side > 0 else (c[i] < top)
                    if not (touched and held):
                        continue
                    ob[3] = True                         # one try per block
                    edge = ob[4] if cfg.stop_at == "swing" else (
                        bottom if side > 0 else top)
                    setups.append((side, edge))

            # --- h. size the first setup that passes the filters
            if np.isfinite(a[i]) and a[i] > 0:
                for side, edge in setups:
                    if cfg.uses_htf and bias[i] != side:
                        reason[i] = "htf_against"
                        continue
                    stop = edge - side * cfg.sl_buffer_atr * a[i]
                    sd = max((c[i] - stop) * side, cfg.min_stop_atr * a[i])
                    if sd > cfg.max_stop_atr * a[i]:
                        reason[i] = "stop_too_wide"
                        continue
                    td = cfg.target_rr * sd
                    if cfg.target_mode == "liquidity":
                        level = swing_hi if side > 0 else swing_lo
                        if np.isfinite(level):
                            td = max(td, (level - c[i]) * side)
                    pos = side
                    pending = (side, sd, td)
                    stop_px[i] = c[i] - side * sd
                    target_px[i] = c[i] + side * td
                    break

            signal[i] = pos
            if pos != 0 and not np.isfinite(stop_px[i]):
                # holding: report the live levels (only the entry bar's
                # levels are used to size and place the order)
                stop_px[i] = sl
                target_px[i] = tp

        out["signal"] = signal
        out["stop_price"] = stop_px
        out["target_price"] = target_px
        out["structure"] = structure
        out["block_reason"] = reason
        return out

    def _zone(self, o, h, l, c, a, start: int, end: int, side: int):
        """The zone left by the move from swing `start` to the break at `end`.

        Returns [bottom, top, born, used, swing] or None. `swing` is the
        low (long) or high (short) the move started from.
        """
        if start < 0:
            return None
        swing = l[start] if side > 0 else h[start]
        if self.config.zone_type == "fvg":
            zone = self._fair_value_gap(h, l, a, start, end, side)
        else:
            zone = self._order_block(o, h, l, c, start, end, -side)
        return None if zone is None else [zone[0], zone[1], end, False, swing]

    @staticmethod
    def _order_block(o, h, l, c, start: int, end: int, candle: int):
        """The last candle of colour `candle` (-1 down, +1 up) in [start, end).

        Falls back to the bar at `start`, the swing the move left from.
        """
        for b in range(end - 1, start - 1, -1):
            if np.sign(c[b] - o[b]) == candle:
                return l[b], h[b]
        return l[start], h[start]

    def _fair_value_gap(self, h, l, a, start: int, end: int, side: int):
        """A three-candle gap inside the move, as (bottom, top), or None.

        Bullish: low of candle 3 above the high of candle 1. Bearish: high
        of candle 3 below the low of candle 1. Gaps under fvg_min_atr x ATR
        are ignored.
        """
        cfg = self.config
        floor = cfg.fvg_min_atr * a[end] if np.isfinite(a[end]) else 0.0
        found = []
        for b in range(max(start + 2, 2), end + 1):
            if side > 0 and l[b] > h[b - 2]:
                bottom, top = h[b - 2], l[b]
            elif side < 0 and h[b] < l[b - 2]:
                bottom, top = h[b], l[b - 2]
            else:
                continue
            if top - bottom >= floor:
                found.append((bottom, top))
        if not found:
            return None
        if cfg.fvg_pick == "largest":
            return max(found, key=lambda z: z[1] - z[0])
        return found[-1]


STRATEGIES = {
    TrendStrategy.name: (TrendStrategy, StrategyConfig),
    SmcStrategy.name: (SmcStrategy, SmcConfig),
}


def build_strategy(config: dict):
    """The strategy named by `strategy:` in the config (default: trend)."""
    name = config.get("strategy", TrendStrategy.name)
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy {name!r}; "
                         f"choose from {sorted(STRATEGIES)}")
    cls, cfg_cls = STRATEGIES[name]
    return cls(cfg_cls.from_yaml(config))


@dataclass
class StrategySlot:
    """One strategy as it runs on the account: its config, tag and magic."""

    name: str
    tag: str           # "" when it is the only strategy, else its name
    magic: int
    config: dict       # the full config with this strategy's overrides


def strategy_slots(config: dict) -> list[StrategySlot]:
    """The strategies to run together.

    `strategies:` is a list of names, or of blocks such as
    {name: smc, risk_per_trade_pct: 0.2, magic_offset: 1, timeframe: H4}.
    Without it, the single `strategy:` is used. Each strategy gets
    execution.magic + magic_offset (default: its position in the list),
    so the EA and the state files keep their positions apart.
    """
    entries = config.get("strategies") or [config.get("strategy",
                                                      TrendStrategy.name)]
    base_magic = int(config.get("execution", {}).get("magic", 20260101))
    multi = len(entries) > 1
    slots, seen = [], set()
    for n, entry in enumerate(entries):
        if isinstance(entry, str):
            entry = {"name": entry}
        name = entry["name"]
        if name not in STRATEGIES:
            raise ValueError(f"unknown strategy {name!r}; "
                             f"choose from {sorted(STRATEGIES)}")
        if name in seen:
            raise ValueError(f"strategy {name!r} is listed twice")
        seen.add(name)

        cfg = copy.deepcopy(config)
        cfg["strategy"] = name
        if "timeframe" in entry:
            cfg["timeframe"] = entry["timeframe"]
        if "risk_per_trade_pct" in entry:
            cfg.setdefault("risk", {})["risk_per_trade_pct"] = float(
                entry["risk_per_trade_pct"])
        magic = base_magic + int(entry.get("magic_offset", n))
        cfg.setdefault("execution", {})["magic"] = magic
        slots.append(StrategySlot(name, name if multi else "", magic, cfg))

    magics = [slot.magic for slot in slots]
    if len(set(magics)) != len(magics):
        raise ValueError("two strategies share a magic number")
    return slots
