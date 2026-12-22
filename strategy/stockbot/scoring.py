"""Official-style performance metrics (pure functions).

MPPM follows Goetzmann, Ingersoll, Spiegel and Welch (2007) as written in
the competition rules:

    MPPM(gamma) = periods / (1 - gamma) * ln( (1/T) * sum_t g_t )
    g_t = ((1 + r_t) / (1 + rf_t)) ** (1 - gamma)

Only the daily splits the platform actually returns are used; missing
splits are never padded with zeros. Ruin or liquidation maps to the
official -100 floor.
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence


def mppm(returns: Sequence[float], rfs: Sequence[float], gamma: float = 10.0, periods: int = 252) -> float | None:
    if len(returns) != len(rfs):
        raise ValueError("returns and rfs must have the same length")
    if not returns:
        return None
    if gamma == 1.0:
        raise ValueError("gamma=1 is the log limit and is not implemented")
    if any((1.0 + r) <= 0.0 for r in returns):
        return -100.0
    total = 0.0
    for r, rf in zip(returns, rfs):
        if (1.0 + rf) <= 0.0:
            raise ValueError("risk-free growth factor must be positive")
        total += ((1.0 + r) / (1.0 + rf)) ** (1.0 - gamma)
    mean = total / len(returns)
    if mean <= 0.0:
        return -100.0
    return periods / (1.0 - gamma) * math.log(mean)


def max_drawdown(equity_points: Iterable[float]) -> float:
    """Largest peak-to-trough fraction, returned non-negative (0.01 = 1%)."""

    peak = None
    worst = 0.0
    for value in equity_points:
        if peak is None or value > peak:
            peak = value
        if peak and peak > 0.0:
            dd = (peak - value) / peak
            if dd > worst:
                worst = dd
    return worst


def compound_return(daily_returns: Sequence[float]) -> float:
    growth = 1.0
    for r in daily_returns:
        growth *= 1.0 + r
    return growth - 1.0


def cash_return(daily_rf: Sequence[float]) -> float:
    return compound_return(list(daily_rf))


def median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def equal_weight_open_to_close(day_data, cost_multiplier: float = 1.0, spread_bps: dict[str, float] | None = None,
                               slippage_bps: float = 0.5, fee_per_share: float = 0.000003,
                               names: Sequence[str] | None = None) -> dict:
    """Equal-weight, open-to-close benchmark over the tradeable universe.

    Buys each symbol at the first regular-session quote (mid = first bar
    open, paying half-spread and slippage) and sells at the last regular
    bar close (bid side), so it pays the same modelled costs as the
    strategies. By default the benchmark symbol itself is excluded. Callers
    can pass ``names`` when a dataset contains extra symbols outside the
    strategy universe.
    """

    eligible = list(names) if names is not None else [
        s for s in day_data.symbols if s != day_data.benchmark
    ]
    missing = [s for s in eligible if s not in day_data.bars]
    if missing:
        raise ValueError(f"benchmark symbols missing from day data: {missing}")
    returns_gross: list[float] = []
    returns_net: list[float] = []
    for sym in eligible:
        first = next((b for b in day_data.bars[sym] if b is not None), None)
        last = next((b for b in reversed(day_data.bars[sym]) if b is not None), None)
        if first is None or last is None or first.open <= 0.0:
            continue
        gross = last.close / first.open - 1.0
        returns_gross.append(gross)
        spread = (spread_bps or {}).get(sym, 1.0) * cost_multiplier
        slip = slippage_bps * cost_multiplier
        entry_price = first.open * (1.0 + (spread / 2.0 + slip) / 1e4)
        exit_price = last.close * (1.0 - (spread / 2.0 + slip) / 1e4)
        fee_drag = 2.0 * fee_per_share * cost_multiplier / max(first.open, 1e-9)
        returns_net.append((exit_price / entry_price - 1.0) - fee_drag)
    return {
        "names": eligible,
        "gross": sum(returns_gross) / len(returns_gross) if returns_gross else 0.0,
        "net": sum(returns_net) / len(returns_net) if returns_net else 0.0,
    }
