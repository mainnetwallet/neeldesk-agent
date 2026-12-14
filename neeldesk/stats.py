"""Performance statistics. Ratios are withheld below 30 closed trades; 30 is a floor, not proof."""
from __future__ import annotations

import math
import random

MIN_SAMPLE = 30


def max_drawdown(equity: list[float]) -> float:
    peak, worst = -math.inf, 0.0
    for v in equity:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst * 100


def sharpe(daily_returns: list[float]) -> float | None:
    n = len(daily_returns)
    if n < 2:
        return None
    mean = sum(daily_returns) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in daily_returns) / (n - 1))
    return mean / sd * math.sqrt(365) if sd else None


def bootstrap(values: list[float], fn, n: int = 1000, seed: int = 7) -> list[float] | None:
    """95% confidence interval by resampling."""
    if len(values) < MIN_SAMPLE:
        return None
    rng = random.Random(seed)
    draws = sorted(fn(rng.choices(values, k=len(values))) for _ in range(n))
    return [draws[int(n * 0.025)], draws[int(n * 0.975) - 1]]


def _curve_drawdown(rs: list[float]) -> float:
    total = peak = worst = 0.0
    for r in rs:
        total += r
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst


def trade_stats(trades: list[dict], *, key_net="net", key_r="r") -> dict:
    """trades: dicts with net result, R multiple, fees and funding."""
    n = len(trades)
    nets = [float(t[key_net]) for t in trades]
    rs = [float(t.get(key_r, 0)) for t in trades]
    out = {"trades": n, "net": sum(nets), "fees": sum(float(t.get("fees", 0)) for t in trades),
           "funding": sum(float(t.get("funding", 0)) for t in trades),
           "win_rate": None, "expectancy_r": None, "profit_factor": None, "max_drawdown_r": None,
           "expectancy_ci": None, "drawdown_ci": None}
    if n < MIN_SAMPLE:
        return out
    gains, losses = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
    out.update(
        win_rate=sum(x > 0 for x in nets) / n * 100, expectancy_r=sum(rs) / n,
        profit_factor=gains / losses if losses else None, max_drawdown_r=_curve_drawdown(rs),
        expectancy_ci=bootstrap(rs, lambda s: sum(s) / len(s)),
        drawdown_ci=bootstrap(rs, _curve_drawdown))
    return out


def grouped(trades: list[dict], field: str, **kw) -> dict:
    groups: dict[str, list[dict]] = {}
    for t in trades:
        groups.setdefault(str(t.get(field) or "-"), []).append(t)
    return {k: trade_stats(v, **kw) for k, v in sorted(groups.items())}
