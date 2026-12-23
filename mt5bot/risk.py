# mt5bot/risk.py
"""Turning a risk percentage into a lot size, safely."""
from __future__ import annotations

import logging

from mt5bot.market_data import SymbolSpec

log = logging.getLogger(__name__)


def position_size(spec: SymbolSpec, equity: float, risk_pct: float,
                  stop_distance: float,
                  max_lots: float | None = None) -> float:
    """Lots such that hitting the stop costs exactly `risk_pct` of equity.

    `stop_distance` is an absolute price distance, not a point count, so
    the caller never has to know the symbol's point size.
    Returns 0.0 whenever a safe size cannot be produced.
    """
    if equity <= 0 or risk_pct <= 0 or stop_distance <= 0:
        return 0.0

    value_per_point = spec.value_per_point()
    stop_points = stop_distance / spec.point
    if value_per_point <= 0 or stop_points <= 0:
        return 0.0

    risk_amount = equity * risk_pct / 100.0
    raw_lots = risk_amount / (stop_points * value_per_point)

    lots = spec.normalize_volume(raw_lots)
    if max_lots is not None:
        lots = min(lots, spec.normalize_volume(max_lots))

    if lots < spec.volume_min:
        minimum_risk = spec.volume_min * stop_points * value_per_point
        if minimum_risk > risk_amount * 1.5:
            log.info(
                "refusing %s: the minimum lot would risk %.2f but the "
                "budget is %.2f", spec.name, minimum_risk, risk_amount,
            )
            return 0.0
        lots = spec.volume_min

    return lots


def risk_of_position(spec: SymbolSpec, entry: float, stop: float,
                     lots: float, equity: float) -> float:
    """What a single open position has at stake, as a percentage."""
    if equity <= 0 or stop <= 0:
        return 0.0
    points = abs(entry - stop) / spec.point
    return points * spec.value_per_point() * lots / equity * 100.0


def breakeven_win_rate(stop_points: float, target_points: float,
                       cost_points: float) -> float:
    """The win rate this setup needs just to break even after costs."""
    denominator = stop_points + target_points
    if denominator <= 0:
        return 1.0
    return (stop_points + cost_points) / denominator
