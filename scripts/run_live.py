# scripts/run_live.py
"""Run the strategy against the terminal and post signals to the EA."""
from __future__ import annotations

import signal
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import LOG_DIR, PROJECT_ROOT, Mt5Settings
from mt5bot.logging_setup import setup_logging
from mt5bot.runner import MultiRunner


def main() -> int:
    log = setup_logging(LOG_DIR, "live")
    config = yaml.safe_load(
        (PROJECT_ROOT / "config" / "strategy.yaml").read_text(encoding="utf-8")
    )

    runner = MultiRunner(config)

    def stop(*_args):
        log.info("stop requested, finishing the current cycle")
        runner.running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    runner.run(Mt5Settings.from_env())
    log.info("runner stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
