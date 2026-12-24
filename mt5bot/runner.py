# mt5bot/runner.py
"""The loop that connects strategy output to the EA, bar by bar."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

import MetaTrader5 as mt5
import pandas as pd

from config.settings import (COMMON_FILES, BRIDGE_NAMESPACE, STATE_DIR,
                             Mt5Settings)
from mt5bot.bridge import Envelope, FileBridge
from mt5bot.connection import mt5_session, preflight
from mt5bot.market_data import (RatesCache, SymbolSpec, latest_bars,
                                measure_server_offset)
from mt5bot.notify import LineNotifier, PositionWatcher, dry_run_message
from mt5bot.risk import position_size
from mt5bot.strategy import build_strategy, config_symbols, strategy_slots

log = logging.getLogger(__name__)


@dataclass
class RunnerState:
    """What has to survive a restart."""

    last_bar_handled: str = ""
    last_signal: int = 0
    day_key: str = ""
    day_start_equity: float = 0.0
    halted: bool = False
    halt_reason: str = ""

    @classmethod
    def load(cls, path: Path) -> "RunnerState":
        if not path.exists():
            return cls()
        try:
            return cls(**json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            log.warning("state file is unreadable, starting fresh")
            return cls()

    def save(self, path: Path) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(self), indent=1),
                             encoding="utf-8")
        temporary.replace(path)


class Runner:
    """Reads bars, asks the strategy, and posts signals to the EA.

    One Runner handles one symbol for one strategy. To trade several,
    build one Runner per (symbol, strategy) with a shared FileBridge and
    drive them with MultiRunner. `tag` names the strategy when more than
    one runs; it keeps the state files apart, and `execution.magic` in the
    config keeps the positions apart at the EA.
    """

    def __init__(self, config: dict, symbol: str | None = None,
                 bridge: FileBridge | None = None, tag: str = ""):
        self.config = config
        self.symbol = symbol or config_symbols(config)[0]
        self.timeframe = config["timeframe"]
        self.execution = config.get("execution", {})
        self.risk_config = config.get("risk", {})
        self.tag = tag
        self.magic = int(self.execution.get("magic", 20260101))
        self.label = f"{self.symbol}/{tag}" if tag else self.symbol

        self.strategy = build_strategy(config)
        self.bridge = bridge or FileBridge(COMMON_FILES, BRIDGE_NAMESPACE)
        suffix = f"_{tag}" if tag else ""
        self.state_path = (STATE_DIR
                           / f"{self.symbol}_{self.timeframe}{suffix}.json")
        self.state = RunnerState.load(self.state_path)
        self.running = True

    def _close(self, reason: str) -> None:
        """Close this runner's positions only: its symbol and its magic."""
        self.bridge.send(Envelope(type="close_all", payload={
            "symbol": self.symbol,
            "magic": self.magic,
            "reason": reason,
        }))

    # ------------------------------------------------------ daily bookkeeping
    def roll_day(self, equity: float) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state.day_key != today:
            self.state.day_key = today
            self.state.day_start_equity = equity
            self.state.halted = False
            self.state.halt_reason = ""
            self.state.save(self.state_path)
            log.info("%s: new trading day, starting equity %.2f",
                     self.label, equity)

    def check_daily_loss(self, equity: float) -> None:
        start = self.state.day_start_equity
        if start <= 0 or self.state.halted:
            return
        limit = self.risk_config.get("daily_loss_limit_pct", 3.0)
        drop = (start - equity) / start * 100.0

        if drop >= limit:
            self.state.halted = True
            self.state.halt_reason = f"daily loss {drop:.2f}% >= {limit}%"
            self.state.save(self.state_path)
            log.error("%s HALT: %s", self.label, self.state.halt_reason)
            self._close(self.state.halt_reason)

    # --------------------------------------------------------------- one pass
    def step(self, spec: SymbolSpec, offset_hours: float) -> None:
        account = mt5.account_info()
        if account is None:
            log.warning("no account information this cycle")
            return

        self.roll_day(account.equity)
        self.check_daily_loss(account.equity)

        bars = int(self.execution.get("bars_to_load", 800))
        frame = latest_bars(self.symbol, self.timeframe, bars, offset_hours)
        htf = None
        cfg = self.strategy.config
        if cfg.uses_htf:
            htf = latest_bars(self.symbol, cfg.htf_timeframe,
                              cfg.htf_bars_needed(), offset_hours)
        signals = self.strategy.compute(frame, htf)

        if len(signals) < 3:
            return

        # index[-1] is still forming, so act on the bar before it
        bar_time = str(signals.index[-2])
        row = signals.iloc[-2]

        if bar_time == self.state.last_bar_handled:
            return
        self.state.last_bar_handled = bar_time

        desired = int(row["signal"])
        previous = self.state.last_signal

        if desired == previous:
            self.state.save(self.state_path)
            return

        if self.state.halted and desired != 0:
            log.info("%s: signal %d suppressed: %s", self.label, desired,
                     self.state.halt_reason)
            self.state.save(self.state_path)
            return

        if desired == 0:
            self._close("strategy went flat")
            log.info("%s bar %s: closing, signal %d -> 0",
                     self.label, bar_time, previous)
        else:
            if previous != 0:
                # Reversal: flatten the old side before opening the new one,
                # otherwise a hedging account ends up holding both.
                self._close(f"reversing {previous} -> {desired}")
                log.info("%s bar %s: reversing, closing %d before %d",
                         self.label, bar_time, previous, desired)
            if int(signals.iloc[-3]["signal"]) == desired:
                # The strategy has held this side since an earlier bar (we
                # started late, or were halted). Its stop and target belong
                # to that earlier entry, so do not join; wait for a fresh one.
                log.info("%s bar %s: signal %d already running, waiting "
                         "for a fresh entry", self.label, bar_time, desired)
            else:
                self.emit_entry(spec, account.equity, desired, row, bar_time)

        self.state.last_signal = desired
        self.state.save(self.state_path)

    def emit_entry(self, spec: SymbolSpec, equity: float, side: int,
                   row: pd.Series, bar_time: str) -> None:
        stop_distance = abs(float(row["close"]) - float(row["stop_price"]))
        if stop_distance <= 0:
            log.warning("%s bar %s: stop distance is zero, skipping",
                        self.label, bar_time)
            return

        lots = position_size(
            spec,
            equity,
            self.risk_config.get("risk_per_trade_pct", 0.5),
            stop_distance,
            max_lots=self.risk_config.get("max_lot_per_order", 0.5),
        )
        if lots <= 0:
            log.info("%s bar %s: computed size is zero, skipping",
                     self.label, bar_time)
            return

        target_points = 0.0
        if pd.notna(row.get("target_price")):
            target_points = (abs(float(row["target_price"])
                                 - float(row["close"])) / spec.point)

        envelope = Envelope(type="signal", payload={
            "symbol": self.symbol,
            "side": "buy" if side > 0 else "sell",
            "volume": lots,
            "sl_points": round(stop_distance / spec.point, 1),
            "tp_points": round(target_points, 1),
            "magic": self.magic,
            "strategy": self.strategy.name,
            "bar_time": bar_time,
        })
        self.bridge.send(envelope)

        log.info("%s bar %s: %s %.2f lots, sl %.0f pts, tp %.0f pts",
                 self.label, bar_time, envelope.payload["side"], lots,
                 envelope.payload["sl_points"],
                 envelope.payload["tp_points"])

    # -------------------------------------------------------------- main loop
    def run(self, settings: Mt5Settings) -> None:
        """Single-symbol entry point, kept for compatibility."""
        MultiRunner(self.config, runners=[self]).run(settings)


class MultiRunner:
    """Drives one Runner per symbol from a single loop and a single bridge.

    One bridge matters: the EA handles messages in file-name order and the
    bridge guarantees that order only for messages it sends itself.
    """

    def __init__(self, config: dict, runners: list[Runner] | None = None):
        self.config = config
        self.execution = config.get("execution", {})
        if runners:
            self.bridge = runners[0].bridge
            self.runners = runners
        else:
            self.bridge = FileBridge(COMMON_FILES, BRIDGE_NAMESPACE)
            self.runners = [Runner(slot.config, symbol, self.bridge, slot.tag)
                            for slot in strategy_slots(config)
                            for symbol in config_symbols(slot.config)]
        self.running = True

    def _keep_going(self) -> bool:
        # A stop request may arrive on the MultiRunner or on any Runner
        return self.running and all(r.running for r in self.runners)

    def run(self, settings: Mt5Settings) -> None:
        notifier = LineNotifier.from_env()
        try:
            self._run(settings, notifier)
        finally:
            notifier.send("⏹ บอทหยุดทำงาน")
            notifier.close()

    def _handle_reply(self, reply: dict, notifier: LineNotifier) -> None:
        payload = reply.get("payload", reply)
        log.info("EA: %s", payload)
        if reply.get("type") != "ack" or not notifier.notify_dry_run:
            return
        sent = self.bridge.recent.get(str(payload.get("request_id", "")))
        if sent is None or sent.type != "signal":
            return
        ok, note = bool(payload.get("ok")), str(payload.get("note", ""))
        # Real fills are announced by the PositionWatcher; here only the
        # signals that did not become positions: dry runs and rejections.
        if (ok and note == "dry run") or not ok:
            notifier.send(dry_run_message(sent.payload, note, ok))

    def _run(self, settings: Mt5Settings, notifier: LineNotifier) -> None:
        poll = float(self.execution.get("poll_seconds", 5.0))
        symbols = [r.symbol for r in self.runners]

        with mt5_session(settings):
            problems = preflight(settings.login)
            for problem in problems:
                log.error("PREFLIGHT: %s", problem)

            offset_hours = measure_server_offset(symbols[0])
            specs = {}
            for symbol in dict.fromkeys(symbols):
                try:
                    specs[symbol] = SymbolSpec.load(symbol)
                except Exception as exc:
                    log.error("%s disabled: %s", symbol, exc)
            active = [r for r in self.runners if r.symbol in specs]
            if not active:
                log.error("no tradable symbols, stopping")
                return

            self.bridge.clear_outbox()
            plans = dict.fromkeys(
                f"{r.strategy.name} {r.timeframe} magic {r.magic}"
                for r in active)
            log.info("running %s on %s, dry_run=%s",
                     "; ".join(plans),
                     ", ".join(dict.fromkeys(r.symbol for r in active)),
                     self.execution.get("dry_run", True))

            watcher = PositionWatcher(
                notifier, {r.magic: r.strategy.name for r in active})
            already_open = watcher.prime()
            symbols_text = ", ".join(dict.fromkeys(r.symbol for r in active))
            notifier.send(
                "▶️ บอทเริ่มทำงาน\n"
                + "\n".join(f"• {p}" for p in plans)
                + f"\nคู่เงิน: {symbols_text}"
                + f"\nออร์เดอร์ของบอทที่เปิดอยู่: {already_open}")
            halted_before = False

            while self._keep_going():
                for runner in active:
                    if not self._keep_going():
                        break
                    try:
                        runner.step(specs[runner.symbol], offset_hours)
                    except Exception:
                        log.exception("%s: cycle failed, continuing",
                                      runner.label)

                self.bridge.send(Envelope(type="heartbeat", payload={
                    "symbols": list(dict.fromkeys(r.symbol for r in active)),
                    "halted": any(r.state.halted for r in active),
                }))

                for reply in self.bridge.receive():
                    self._handle_reply(reply, notifier)

                try:
                    watcher.poll()
                except Exception:
                    log.exception("position watch failed, continuing")

                halted_now = any(r.state.halted for r in active)
                if halted_now and not halted_before:
                    reasons = {r.state.halt_reason for r in active
                               if r.state.halted}
                    notifier.send("⛔ หยุดเทรดวันนี้: " + "; ".join(reasons))
                halted_before = halted_now

                time.sleep(poll)
