# config/settings.py
"""Every path and every tunable value the bot needs, in one place."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = PROJECT_ROOT / "logs"
STATE_DIR = PROJECT_ROOT / "state"
MQL5_DIR = PROJECT_ROOT / "mql5"

for directory in (DATA_DIR, LOG_DIR, STATE_DIR):
    directory.mkdir(parents=True, exist_ok=True)

# Where MetaTrader 5 keeps the folder that every terminal shares
COMMON_FILES = (
    Path(os.environ.get("APPDATA", ""))
    / "MetaQuotes" / "Terminal" / "Common" / "Files"
)

BRIDGE_NAMESPACE = "mt5bot"


@dataclass(frozen=True)
class Mt5Settings:
    """Credentials for the terminal, read from the environment."""

    login: int
    password: str
    server: str
    terminal_path: str | None = None
    timeout_ms: int = 60_000

    @classmethod
    def from_env(cls) -> "Mt5Settings":
        missing = [
            name for name in ("MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER")
            if not os.environ.get(name)
        ]
        if missing:
            raise RuntimeError(
                "missing environment variables: " + ", ".join(missing)
                + ". Copy .env.example to .env and fill it in."
            )

        try:
            login = int(os.environ["MT5_LOGIN"])
        except ValueError as exc:
            raise RuntimeError("MT5_LOGIN must be a number") from exc

        return cls(
            login=login,
            password=os.environ["MT5_PASSWORD"],
            server=os.environ["MT5_SERVER"],
            terminal_path=os.environ.get("MT5_PATH") or None,
        )

    def masked(self) -> str:
        """Safe to print: shows who we are without showing the password."""
        return f"account {self.login} on {self.server}"


def live_trading_allowed() -> bool:
    """A live account is only touched when this is set on purpose."""
    return os.environ.get("MT5BOT_ALLOW_LIVE") == "yes-i-am-sure"
