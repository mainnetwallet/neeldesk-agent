"""S1-S4 setup detection. Pure functions over closed candles only (no look-ahead).

In the AI books these are ideas; in the benchmark (shadow book and backtest) they are rules.
S0 (daily slow trend) lives in sim.S0Book.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from ..domain import LONG, SHORT, Candle
from ..market import indicators as ind
from ..market import regime as rg

DEFAULTS = {"s1_stop_atr": 1.5, "s2_vol_ratio": 1.5, "s3_rsi": 30.0, "s4_funding": 0.0005,
            "trail_atr": 2.5, "shock_atr_mult": 2.5}


@dataclass
class Signal:
    setup: str
    symbol: str
    direction: str
    ts: int
    price: float
    stop: float
    targets: list[tuple[float, float]] = field(default_factory=list)  # (price, close %)
    trail_atr: float = 0.0
    breakeven: bool = False
    regime: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SetupInput:
    symbol: str
    m15: list[Candle]
    h1: list[Candle]
    h4: list[Candle]
    funding: float | None = None
    oi: list[float] = field(default_factory=list)
    r1: str = ""  # regimes may be passed in when the caller has them cached
    r4: str = ""


def _r_targets(price: float, stop: float, sign: int) -> list[tuple[float, float]]:
    risk = abs(price - stop)
    return [(price + sign * risk, 30.0), (price + sign * 2 * risk, 30.0)]


def _make(setup, x: SetupInput, direction, stop, params, regime, targets=None, breakeven=True, trail=None):
    bar = x.m15[-1]
    sign = 1 if direction == LONG else -1
    if (bar.close - stop) * sign <= 0:
        return None
    return Signal(setup, x.symbol, direction, bar.close_time, bar.close, stop,
                  targets or _r_targets(bar.close, stop, sign),
                  params["trail_atr"] if trail is None else trail, breakeven, regime)


def s1_trend_pullback(x: SetupInput, p: dict) -> Signal | None:
    r4 = x.r4 or rg.classify(x.h4, p["shock_atr_mult"])
    r1 = x.r1 or rg.classify(x.h1, p["shock_atr_mult"])
    if r4 != r1 or r1 not in (rg.TREND_UP, rg.TREND_DOWN):
        return None
    sign = 1 if r1 == rg.TREND_UP else -1
    closes = [c.close for c in x.m15]
    ema20, vwap, atr = ind.ema(closes, 20), ind.vwap(x.m15), ind.atr(x.m15)[-1]
    bar, prev = x.m15[-1], x.m15[-2]
    if atr is None or ema20[-1] is None:
        return None
    for level_now, level_prev in ((ema20[-1], ema20[-2]), (vwap[-1], vwap[-2])):
        if level_now is None or level_prev is None:
            continue
        touched = ((bar.low <= level_now or prev.low <= level_prev) if sign > 0
                   else (bar.high >= level_now or prev.high >= level_prev))
        if touched and (bar.close - level_now) * sign > 0 and (bar.close - bar.open) * sign > 0:
            window = x.m15[-10:]
            swing = min(c.low for c in window) if sign > 0 else max(c.high for c in window)
            atr_stop = bar.close - sign * p["s1_stop_atr"] * atr
            stop = min(swing, atr_stop) if sign > 0 else max(swing, atr_stop)  # the farther one
            return _make("S1", x, LONG if sign > 0 else SHORT, stop, p, r1)
    return None


def s2_volatility_breakout(x: SetupInput, p: dict) -> Signal | None:
    bar = x.m15[-1]
    history = [c for c in x.h1 if c.close_time < bar.open_time]
    if len(history) < 70:
        return None
    # The squeeze is judged on the hours before the breakout bar.
    regime = x.r1 if x.r1 and history[-1].close_time == x.h1[-1].close_time else rg.classify(history, p["shock_atr_mult"])
    if regime != rg.SQUEEZE:
        return None
    hi, lo = max(c.high for c in history[-20:]), min(c.low for c in history[-20:])
    atr = ind.atr(x.m15)[-1]
    avg_volume = sum(c.volume for c in x.m15[-21:-1]) / 20
    oi_rising = len(x.oi) >= 5 and x.oi[-1] > x.oi[-5]
    if atr is None or bar.volume < p["s2_vol_ratio"] * avg_volume or not oi_rising:
        return None
    if bar.close > hi:
        return _make("S2", x, LONG, hi - 0.25 * atr, p, rg.SQUEEZE)
    if bar.close < lo:
        return _make("S2", x, SHORT, lo + 0.25 * atr, p, rg.SQUEEZE)
    return None


def s3_range_reversion(x: SetupInput, p: dict) -> Signal | None:
    if (x.r1 or rg.classify(x.h1, p["shock_atr_mult"])) != rg.RANGE:
        return None
    bar = x.m15[-1]
    history = [c for c in x.h1 if c.close_time < bar.open_time][-48:]
    if len(history) < 48:
        return None
    hi, lo = max(c.high for c in history), min(c.low for c in history)
    width = hi - lo
    rsi = ind.rsi([c.close for c in x.m15])
    atr = ind.atr(x.m15)[-1]
    if width <= 0 or atr is None or rsi[-2] is None or bar.volume <= 0:
        return None
    buy_share = bar.taker_buy / bar.volume
    middle = (bar.high + bar.low) / 2
    if (lo <= bar.close <= lo + 0.1 * width and min(rsi[-2:]) < p["s3_rsi"]
            and buy_share < 0.45 and bar.close >= middle):  # sellers absorbed
        targets = [((hi + lo) / 2, 50.0), (hi - 0.1 * width, 50.0)]
        return _make("S3", x, LONG, lo - 0.5 * atr, p, rg.RANGE, targets, breakeven=False, trail=0.0)
    if (hi - 0.1 * width <= bar.close <= hi and max(rsi[-2:]) > 100 - p["s3_rsi"]
            and buy_share > 0.55 and bar.close <= middle):
        targets = [((hi + lo) / 2, 50.0), (lo + 0.1 * width, 50.0)]
        return _make("S3", x, SHORT, hi + 0.5 * atr, p, rg.RANGE, targets, breakeven=False, trail=0.0)
    return None


def s4_crowding_reversal(x: SetupInput, p: dict) -> Signal | None:
    bar = x.m15[-1]
    if not x.h1 or x.h1[-1].close_time != bar.close_time:  # evaluated on 1h closes
        return None
    if x.funding is None or abs(x.funding) < p["s4_funding"] or len(x.oi) < 20:
        return None
    if sum(v <= x.oi[-1] for v in x.oi) / len(x.oi) < 0.9:
        return None
    highs, lows = ind.swings(x.h1[-60:])
    last, prev = x.h1[-1], x.h1[-2]
    if x.funding > 0 and lows and last.close < lows[-1][1] <= prev.close:
        return _make("S4", x, SHORT, max(c.high for c in x.h1[-24:]), p, "ANY")
    if x.funding < 0 and highs and last.close > highs[-1][1] >= prev.close:
        return _make("S4", x, LONG, min(c.low for c in x.h1[-24:]), p, "ANY")
    return None


def detect(x: SetupInput, params: dict | None = None) -> list[Signal]:
    if len(x.m15) < 60 or len(x.h1) < 70 or len(x.h4) < 30:
        return []
    p = {**DEFAULTS, **(params or {})}
    found = (f(x, p) for f in (s1_trend_pullback, s2_volatility_breakout, s3_range_reversion,
                               s4_crowding_reversal))
    return [s for s in found if s]
