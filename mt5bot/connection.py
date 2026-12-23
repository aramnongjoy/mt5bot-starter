# mt5bot/connection.py
"""Opening and closing the terminal session safely."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

import MetaTrader5 as mt5

from config.settings import Mt5Settings, live_trading_allowed

log = logging.getLogger(__name__)


class Mt5Error(RuntimeError):
    """Raised when the terminal reports something we cannot recover from."""


def last_error() -> str:
    code, message = mt5.last_error()
    return f"code={code} message={message}"


@contextmanager
def mt5_session(settings: Mt5Settings,
                require_demo: bool = True) -> Iterator[None]:
    """Connect, hand control to the caller, then always disconnect."""
    kwargs = {
        "login": settings.login,
        "password": settings.password,
        "server": settings.server,
        "timeout": settings.timeout_ms,
    }
    if settings.terminal_path:
        kwargs["path"] = settings.terminal_path

    if not mt5.initialize(**kwargs):
        raise Mt5Error(f"initialize failed: {last_error()}")

    terminal = mt5.terminal_info()
    account = mt5.account_info()

    if terminal is None or account is None:
        mt5.shutdown()
        raise Mt5Error(f"terminal is not ready: {last_error()}")

    is_demo = account.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO
    if require_demo and not is_demo and not live_trading_allowed():
        mt5.shutdown()
        raise Mt5Error(
            f"account {account.login} is LIVE. Set MT5BOT_ALLOW_LIVE="
            f"yes-i-am-sure in .env only when you really mean it."
        )

    if not terminal.trade_allowed:
        log.warning(
            "AutoTrading is switched off in the terminal. Data will work "
            "but orders will be rejected with retcode 10027."
        )

    log.info("connected: %s balance=%.2f %s build=%s demo=%s",
             settings.masked(), account.balance, account.currency,
             terminal.build, is_demo)

    try:
        yield
    finally:
        mt5.shutdown()
        log.info("terminal session closed")


def preflight(expected_login: int) -> list[str]:
    """Problems that would make trading unsafe right now."""
    problems: list[str] = []

    terminal = mt5.terminal_info()
    account = mt5.account_info()

    if terminal is None or account is None:
        return ["cannot read terminal or account information"]

    if not terminal.connected:
        problems.append("the terminal is not connected to the trade server")
    if not terminal.trade_allowed:
        problems.append("AutoTrading is switched off in the terminal")
    if account.login != expected_login:
        problems.append(
            f"connected to account {account.login}, expected {expected_login}"
        )
    if account.margin_level and 0 < account.margin_level < 200:
        problems.append(f"margin level is only {account.margin_level:.0f}%")

    return problems
