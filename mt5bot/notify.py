# mt5bot/notify.py
"""LINE push messages when the bot's positions open or close.

Settings come from .env:
    LINE_CHANNEL_ACCESS_TOKEN   channel access token (Messaging API)
    LINE_USER_ID                the user (or group) that receives messages
    LINE_NOTIFY                 "off" disables messages (default: on)
    LINE_NOTIFY_DRY_RUN         "off" skips the EA's dry-run replies (default: on)

Messages go out on a background thread so a slow or failing LINE API never
holds up the trading loop. Failures are logged and dropped.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import MetaTrader5 as mt5

log = logging.getLogger(__name__)

PUSH_URL = "https://api.line.me/v2/bot/message/push"
MAX_TEXT = 5000                     # LINE's limit for one text message


def _on(name: str, default: bool = True) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value not in ("0", "off", "no", "false")


class LineNotifier:
    """Sends text messages with the LINE Messaging API push endpoint."""

    def __init__(self, token: str, to: str, notify_dry_run: bool = True,
                 timeout: float = 10.0):
        self.enabled = bool(token and to)
        self.notify_dry_run = notify_dry_run
        self._token = token
        self._to = to
        self._timeout = timeout
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=200)
        self._thread: threading.Thread | None = None
        if self.enabled:
            self._thread = threading.Thread(target=self._worker,
                                            name="line-notify", daemon=True)
            self._thread.start()

    @classmethod
    def from_env(cls) -> "LineNotifier":
        token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
        to = os.environ.get("LINE_USER_ID", "").strip()
        if not _on("LINE_NOTIFY"):
            log.info("LINE messages switched off (LINE_NOTIFY)")
            return cls("", "")
        if not (token and to):
            log.info("LINE messages off: LINE_CHANNEL_ACCESS_TOKEN or "
                     "LINE_USER_ID is empty in .env")
            return cls("", "")
        log.info("LINE messages on")
        return cls(token, to, notify_dry_run=_on("LINE_NOTIFY_DRY_RUN"))

    def send(self, text: str) -> None:
        """Queue a message; never blocks and never raises."""
        if not self.enabled:
            return
        try:
            self._queue.put_nowait(text[:MAX_TEXT])
        except queue.Full:
            log.warning("LINE queue full, message dropped")

    def close(self, wait: float = 10.0) -> None:
        """Flush what is queued, then stop the worker."""
        if not self._thread:
            return
        try:
            self._queue.put(None, timeout=wait)
        except queue.Full:
            return
        self._thread.join(wait)

    def _worker(self) -> None:
        while True:
            text = self._queue.get()
            if text is None:
                return
            self._push(text)

    def _push(self, text: str) -> None:
        body = json.dumps({
            "to": self._to,
            "messages": [{"type": "text", "text": text}],
        }).encode("utf-8")
        request = urllib.request.Request(
            PUSH_URL, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self._token}"})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout):
                pass
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            log.warning("LINE push failed: HTTP %s %s", exc.code, detail)
        except Exception as exc:                     # network, timeout, ...
            log.warning("LINE push failed: %s", exc)


# ---------------------------------------------------------------- messages
_CLOSE_REASONS = {
    getattr(mt5, "DEAL_REASON_SL", 4): "ชน SL",
    getattr(mt5, "DEAL_REASON_TP", 5): "ชน TP",
    getattr(mt5, "DEAL_REASON_EXPERT", 3): "บอทสั่งปิด",
    getattr(mt5, "DEAL_REASON_CLIENT", 0): "ปิดเองจากเครื่อง",
    getattr(mt5, "DEAL_REASON_MOBILE", 1): "ปิดเองจากมือถือ",
    getattr(mt5, "DEAL_REASON_WEB", 2): "ปิดเองจากเว็บ",
    getattr(mt5, "DEAL_REASON_SO", 6): "Stop Out",
}


def _side(position_type: int) -> str:
    return "BUY" if position_type == mt5.POSITION_TYPE_BUY else "SELL"


def _price(value: float, digits: int) -> str:
    return f"{value:.{digits}f}" if value else "-"


def _digits(symbol: str) -> int:
    info = mt5.symbol_info(symbol)
    return int(info.digits) if info else 5


def _currency() -> str:
    account = mt5.account_info()
    return account.currency if account else ""


@dataclass
class _Open:
    ticket: int
    symbol: str
    side: str
    volume: float
    price: float
    magic: int
    opened: datetime


class PositionWatcher:
    """Spots the bot's positions opening and closing between two polls.

    It reads positions straight from the terminal, so it also sees closes
    the bot never asked for: stop loss, take profit, manual, stop out.
    """

    def __init__(self, notifier: LineNotifier, strategy_names: dict[int, str]):
        self.notifier = notifier
        self.names = strategy_names            # magic -> strategy name
        self.known: dict[int, _Open] = {}
        self.unresolved: dict[int, tuple[_Open, int]] = {}   # closed, tries

    def _ours(self) -> dict[int, _Open]:
        positions = mt5.positions_get() or ()
        return {
            p.ticket: _Open(p.ticket, p.symbol, _side(p.type), p.volume,
                            p.price_open, p.magic,
                            datetime.fromtimestamp(p.time, timezone.utc))
            for p in positions if p.magic in self.names
        }

    def prime(self) -> int:
        """Remember what is already open, without announcing it."""
        self.known = self._ours()
        return len(self.known)

    def poll(self) -> None:
        if not self.notifier.enabled:
            return
        current = self._ours()

        for ticket in current.keys() - self.known.keys():
            self._announce_open(ticket)

        for ticket in self.known.keys() - current.keys():
            self.unresolved[ticket] = (self.known[ticket], 0)
        self.known = current

        for ticket, (pos, tries) in list(self.unresolved.items()):
            if self._announce_close(pos) or tries >= 5:
                if tries >= 5:
                    self.notifier.send(
                        f"🔔 ปิดออร์เดอร์ #{ticket} {pos.symbol} {pos.side} "
                        f"{pos.volume:.2f} (ไม่พบรายละเอียดใน history)")
                del self.unresolved[ticket]
            else:
                self.unresolved[ticket] = (pos, tries + 1)

    def _announce_open(self, ticket: int) -> None:
        found = mt5.positions_get(ticket=ticket)
        if not found:
            return
        p = found[0]
        digits = _digits(p.symbol)
        self.notifier.send(
            f"🟢 เปิดออร์เดอร์ {p.symbol} {_side(p.type)} {p.volume:.2f} lot\n"
            f"กลยุทธ์: {self.names.get(p.magic, p.magic)}\n"
            f"ราคา: {_price(p.price_open, digits)}\n"
            f"SL: {_price(p.sl, digits)}  TP: {_price(p.tp, digits)}\n"
            f"ticket #{p.ticket}")

    def _announce_close(self, pos: _Open) -> bool:
        """Report a closed position; False if its deals are not in yet."""
        deals = mt5.history_deals_get(position=pos.ticket)
        if not deals:
            # some builds need a date range before the position filter works
            start = pos.opened - timedelta(days=1)
            end = datetime.now(timezone.utc) + timedelta(days=1)
            deals = [d for d in (mt5.history_deals_get(start, end) or ())
                     if d.position_id == pos.ticket]
        exits = [d for d in deals or ()
                 if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY)]
        if not exits:
            return False

        last = max(exits, key=lambda d: d.time_msc)
        profit = sum(d.profit + d.swap + d.commission + getattr(d, "fee", 0.0)
                     for d in deals)
        digits = _digits(pos.symbol)
        icon = "✅" if profit >= 0 else "🔴"
        # deal and position times share the server clock, so this is exact
        held = datetime.fromtimestamp(last.time, timezone.utc) - pos.opened
        hours = held.total_seconds() / 3600
        self.notifier.send(
            f"{icon} ปิดออร์เดอร์ {pos.symbol} {pos.side} {pos.volume:.2f} lot\n"
            f"กลยุทธ์: {self.names.get(pos.magic, pos.magic)}\n"
            f"เหตุผล: {_CLOSE_REASONS.get(last.reason, f'reason {last.reason}')}\n"
            f"ราคา: {_price(pos.price, digits)} → {_price(last.price, digits)}\n"
            f"กำไร/ขาดทุน: {profit:+.2f} {_currency()}\n"
            f"ถือ {hours:.1f} ชม.  ticket #{pos.ticket}")
        return True


def dry_run_message(envelope_payload: dict, note: str, ok: bool) -> str:
    """Text for the EA's reply to a signal it did not execute for real."""
    p = envelope_payload
    head = "🧪 [DRY RUN] จะเปิด" if ok else "⚠️ EA ปฏิเสธคำสั่ง"
    text = (f"{head} {p.get('symbol')} {str(p.get('side', '')).upper()} "
            f"{p.get('volume')} lot\n"
            f"กลยุทธ์: {p.get('strategy')}\n"
            f"SL {p.get('sl_points')} จุด  TP {p.get('tp_points')} จุด")
    if not ok:
        text += f"\nเหตุผล: {note}"
    return text
