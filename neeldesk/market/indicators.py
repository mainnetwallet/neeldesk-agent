"""Indicators computed in code. All series align with the input; warm-up positions are None."""
from __future__ import annotations

import math

from ..domain import Candle


def sma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def ema(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def _wilder(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = (prev * (n - 1) + values[i]) / n
        out[i] = prev
    return out


def rsi(closes: list[float], n: int = 14) -> list[float | None]:
    if len(closes) <= n:
        return [None] * len(closes)
    gains = [max(b - a, 0) for a, b in zip(closes, closes[1:])]
    losses = [max(a - b, 0) for a, b in zip(closes, closes[1:])]
    out: list[float | None] = [None]
    for g, l in zip(_wilder(gains, n), _wilder(losses, n)):
        if g is None:
            out.append(None)
        elif l == 0:
            out.append(100.0 if g > 0 else 50.0)
        else:
            out.append(100 - 100 / (1 + g / l))
    return out


def true_range(candles: list[Candle]) -> list[float]:
    out = []
    for i, c in enumerate(candles):
        prev = candles[i - 1].close if i else c.open
        out.append(max(c.high - c.low, abs(c.high - prev), abs(c.low - prev)))
    return out


def atr(candles: list[Candle], n: int = 14) -> list[float | None]:
    return _wilder(true_range(candles), n)


def adx(candles: list[Candle], n: int = 14) -> list[float | None]:
    size = len(candles)
    out: list[float | None] = [None] * size
    if size < 2 * n + 1:
        return out
    plus, minus = [], []
    for prev, cur in zip(candles, candles[1:]):
        up, down = cur.high - prev.high, prev.low - cur.low
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    tr = _wilder(true_range(candles)[1:], n)
    pdm, mdm = _wilder(plus, n), _wilder(minus, n)
    dx = []
    for t, p, m in zip(tr, pdm, mdm):
        if t is None:
            continue
        pdi, mdi = (100 * p / t, 100 * m / t) if t else (0.0, 0.0)
        dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0)
    smoothed = _wilder(dx, n)
    offset = size - len(smoothed)
    for i, v in enumerate(smoothed):
        out[offset + i] = v
    return out


def macd(closes: list[float], fast=12, slow=26, signal=9):
    f, s = ema(closes, fast), ema(closes, slow)
    line = [a - b if a is not None and b is not None else None for a, b in zip(f, s)]
    valid = [v for v in line if v is not None]
    sig = [None] * (len(line) - len(valid)) + ema(valid, signal)
    hist = [a - b if a is not None and b is not None else None for a, b in zip(line, sig)]
    return line, sig, hist


def bollinger(closes: list[float], n: int = 20, k: float = 2.0):
    mid = sma(closes, n)
    upper, lower, width = [None] * len(closes), [None] * len(closes), [None] * len(closes)
    for i, m in enumerate(mid):
        if m is None:
            continue
        window = closes[i - n + 1: i + 1]
        sd = math.sqrt(sum((x - m) ** 2 for x in window) / n)
        upper[i], lower[i] = m + k * sd, m - k * sd
        width[i] = (upper[i] - lower[i]) / m if m else 0.0
    return mid, upper, lower, width


def vwap(candles: list[Candle]) -> list[float | None]:
    """Session VWAP, reset at each UTC day."""
    out, day, pv, vol = [], None, 0.0, 0.0
    for c in candles:
        d = c.open_time // 86_400_000
        if d != day:
            day, pv, vol = d, 0.0, 0.0
        pv += (c.high + c.low + c.close) / 3 * c.volume
        vol += c.volume
        out.append(pv / vol if vol else None)
    return out


def volume_profile(candles: list[Candle], bins: int = 24) -> dict:
    if not candles:
        return {}
    lo, hi = min(c.low for c in candles), max(c.high for c in candles)
    width = (hi - lo) / bins or 1e-9
    volumes = [0.0] * bins
    for c in candles:
        idx = min(bins - 1, int(((c.high + c.low + c.close) / 3 - lo) / width))
        volumes[idx] += c.volume
    total = sum(volumes) or 1.0
    poc = max(range(bins), key=volumes.__getitem__)
    lo_i = hi_i = poc
    covered = volumes[poc]
    while covered / total < 0.7 and (lo_i > 0 or hi_i < bins - 1):
        below = volumes[lo_i - 1] if lo_i > 0 else -1.0
        above = volumes[hi_i + 1] if hi_i < bins - 1 else -1.0
        if above >= below:
            hi_i += 1
            covered += above
        else:
            lo_i -= 1
            covered += below
    return {"poc": lo + (poc + 0.5) * width, "value_low": lo + lo_i * width,
            "value_high": lo + (hi_i + 1) * width}


def swings(candles: list[Candle], wing: int = 2):
    """Confirmed swing highs and lows (needs `wing` bars on both sides, so no look-ahead)."""
    highs, lows = [], []
    for i in range(wing, len(candles) - wing):
        window = candles[i - wing: i + wing + 1]
        if candles[i].high == max(c.high for c in window):
            highs.append((i, candles[i].high))
        if candles[i].low == min(c.low for c in window):
            lows.append((i, candles[i].low))
    return highs, lows


def structure(candles: list[Candle]) -> str:
    highs, lows = swings(candles)
    if len(highs) < 2 or len(lows) < 2:
        return "UNCLEAR"
    hh, hl = highs[-1][1] > highs[-2][1], lows[-1][1] > lows[-2][1]
    if hh and hl:
        return "UPTREND"
    if not hh and not hl:
        return "DOWNTREND"
    return "MIXED"


def summary(candles: list[Candle]) -> dict:
    """Latest indicator values for the context package."""
    if len(candles) < 2:
        return {}
    closes = [c.close for c in candles]
    line, sig, hist = macd(closes)
    mid, upper, lower, width = bollinger(closes)
    values = {
        "close": closes[-1], "ema20": ema(closes, 20)[-1], "ema50": ema(closes, 50)[-1],
        "ema200": ema(closes, 200)[-1], "vwap": vwap(candles)[-1], "rsi14": rsi(closes)[-1],
        "macd": line[-1], "macd_signal": sig[-1], "macd_hist": hist[-1], "atr14": atr(candles)[-1],
        "adx14": adx(candles)[-1], "bb_upper": upper[-1], "bb_mid": mid[-1], "bb_lower": lower[-1],
        "bb_width": width[-1],
    }
    out = {k: (round(v, 8) if isinstance(v, float) else v) for k, v in values.items()}
    out["structure"] = structure(candles[-120:])
    out["volume_profile"] = volume_profile(candles[-200:])
    return out
