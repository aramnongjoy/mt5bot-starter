# scripts/download.py
"""Fill the local cache with history for a symbol."""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import DATA_DIR, LOG_DIR, Mt5Settings
from mt5bot.connection import mt5_session
from mt5bot.logging_setup import setup_logging
from mt5bot.market_data import RatesCache, measure_server_offset


def main() -> int:
    parser = argparse.ArgumentParser(description="download price history")
    parser.add_argument("--symbol", default="EURUSD")
    parser.add_argument("--timeframe", default="H1")
    parser.add_argument("--years", type=float, default=3.0)
    args = parser.parse_args()

    log = setup_logging(LOG_DIR, "download")
    settings = Mt5Settings.from_env()

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(args.years * 365))

    with mt5_session(settings):
        offset = measure_server_offset(args.symbol)
        cache = RatesCache(DATA_DIR, offset)
        frame = cache.update(args.symbol, args.timeframe, start, end)

    if frame.empty:
        log.error("no data was downloaded: open the chart in the terminal "
                  "and scroll left to force a history download, then retry")
        return 1

    log.info("%s %s: %d bars from %s to %s", args.symbol, args.timeframe,
             len(frame), frame.index[0], frame.index[-1])

    gaps = frame.index.to_series().diff().dropna()
    log.info("largest gap in the data: %s", gaps.max())
    return 0


if __name__ == "__main__":
    sys.exit(main())
