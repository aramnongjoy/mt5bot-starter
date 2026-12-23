# mt5bot/logging_setup.py
"""One logging configuration for every entry point."""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-16s | %(message)s"
_CONFIGURED = False


def setup_logging(log_dir: Path, name: str = "mt5bot",
                  level: int = logging.INFO) -> logging.Logger:
    """Configure console and rotating file output exactly once."""
    global _CONFIGURED

    root = logging.getLogger()
    if not _CONFIGURED:
        log_dir.mkdir(parents=True, exist_ok=True)
        root.setLevel(level)
        root.handlers.clear()

        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(console)

        rotating = RotatingFileHandler(
            log_dir / f"{name}.log",
            maxBytes=8 * 1024 * 1024,
            backupCount=8,
            encoding="utf-8",
        )
        rotating.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(rotating)

        logging.getLogger("matplotlib").setLevel(logging.WARNING)
        _CONFIGURED = True

    return logging.getLogger(name)
