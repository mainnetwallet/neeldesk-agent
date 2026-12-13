"""Regime from 4h and 1h candles. SHOCK is information, not a block."""
from __future__ import annotations

from statistics import median

from ..domain import Candle
from . import indicators as ind

TREND_UP, TREND_DOWN, RANGE, SQUEEZE, SHOCK, NEUTRAL, UNKNOWN = (
    "TREND_UP", "TREND_DOWN", "RANGE", "SQUEEZE", "SHOCK", "NEUTRAL", "UNKNOWN")


def classify(candles: list[Candle], shock_atr_mult: float = 2.5, news_shock: bool = False) -> str:
    if len(candles) < 70:
        return UNKNOWN
    closes = [c.close for c in candles]
    atrs = [a / c for a, c in zip(ind.atr(candles), closes) if a is not None]
    if news_shock or (len(atrs) > 20 and atrs[-1] > shock_atr_mult * median(atrs[-120:])):
        return SHOCK
    widths = [w for w in ind.bollinger(closes)[3] if w is not None][-120:]
    if len(widths) >= 50:
        rank = sum(w < widths[-1] for w in widths) / len(widths)
        if rank < 0.20:
            return SQUEEZE
    adx = ind.adx(candles)[-1]
    ema50 = ind.ema(closes, 50)
    if adx is None or ema50[-6] is None:
        return UNKNOWN
    slope = ema50[-1] - ema50[-6]
    if adx > 25 and slope != 0:
        return TREND_UP if slope > 0 else TREND_DOWN
    if adx < 20:
        return RANGE
    return NEUTRAL
