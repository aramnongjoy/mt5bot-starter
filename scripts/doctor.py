# scripts/doctor.py
"""Run this first on a new machine: it checks everything at once."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import MetaTrader5 as mt5

from config.settings import COMMON_FILES, LOG_DIR, Mt5Settings
from mt5bot.connection import mt5_session, preflight
from mt5bot.logging_setup import setup_logging
from mt5bot.market_data import SymbolSpec, measure_server_offset

# Base names only: the broker's account-type suffix (EURUSDm, EURUSDc, ...)
# is found on the server. The first entry also measures the clock offset.
WATCHLIST = ["EURUSD", "XAUUSD", "BTCUSD"]


def resolve_symbol(base: str) -> str | None:
    """The server's name for `base`: exact match first, else shortest suffix."""
    if mt5.symbol_info(base) is not None:
        return base
    candidates = mt5.symbols_get(base + "*") or ()
    names = sorted((s.name for s in candidates), key=len)
    return names[0] if names else None


def main() -> int:
    log = setup_logging(LOG_DIR, "doctor")
    settings = Mt5Settings.from_env()

    log.info("common files folder: %s", COMMON_FILES)
    if not COMMON_FILES.exists():
        log.error("that folder does not exist: is MetaTrader 5 installed?")
        return 1

    with mt5_session(settings):
        problems = preflight(settings.login)
        for problem in problems:
            log.error("PREFLIGHT: %s", problem)
        if not problems:
            log.info("PREFLIGHT: everything looks healthy")

        resolved = {base: resolve_symbol(base) for base in WATCHLIST}
        for base, name in resolved.items():
            if name is None:
                log.error("%-8s not found on this server", base)

        available = [name for name in resolved.values() if name]
        if not available:
            log.error("none of the watchlist symbols exist on this server")
            return 1

        offset = measure_server_offset(available[0])
        log.info("server clock is %+.1f hours from UTC", offset)

        for symbol in available:
            try:
                spec = SymbolSpec.load(symbol)
            except Exception as exc:
                log.error("%-8s unavailable: %s", symbol, exc)
                continue

            tick = mt5.symbol_info_tick(symbol)
            spread = ((tick.ask - tick.bid) / spec.point
                      if tick else float("nan"))

            if spec.value_per_point() <= 0:
                problems.append(f"{symbol}: value per point is 0")
                log.error("%-8s value per point is 0: position sizing "
                          "and backtests would be wrong", symbol)

            log.info(
                "%-8s digits=%d contract=%g value/point=%.4f spread=%.0f "
                "vol[%.2f..%.2f step %.2f] stops=%d",
                spec.name, spec.digits, spec.contract_size,
                spec.value_per_point(), spread,
                spec.volume_min, spec.volume_max, spec.volume_step,
                spec.stops_level,
            )

    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
