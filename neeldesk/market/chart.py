"""Candlestick PNG for the agents. Pure Python (zlib only), no system packages."""
from __future__ import annotations

import struct
import zlib

from ..domain import Candle
from . import indicators as ind

BG, GRID, UP, DOWN, TEXT = (11, 16, 28), (32, 42, 64), (64, 196, 160), (232, 96, 112), (170, 184, 210)
EMA20, EMA50, VWAP = (96, 165, 250), (250, 176, 66), (190, 130, 250)
FONT = {  # 3x5 bitmap digits for price labels
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111",
    "4": "101101111001001", "5": "111100111001111", "6": "111100111101111", "7": "111001001001001",
    "8": "111101111101111", "9": "111101111001111", ".": "000000000000010", "-": "000000111000000",
}


class Canvas:
    def __init__(self, w: int, h: int):
        self.w, self.h = w, h
        self.px = bytearray(bytes(BG) * (w * h))

    def dot(self, x, y, color):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.px[i:i + 3] = bytes(color)

    def rect(self, x0, y0, x1, y1, color):
        for y in range(max(0, y0), min(self.h, y1 + 1)):
            a, b = max(0, x0), min(self.w - 1, x1)
            if b >= a:
                self.px[(y * self.w + a) * 3:(y * self.w + b + 1) * 3] = bytes(color) * (b - a + 1)

    def line(self, x0, y0, x1, y1, color):
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(steps + 1):
            self.dot(round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps), color)

    def text(self, x, y, s, color=TEXT, scale=2):
        for ch in s:
            glyph = FONT.get(ch)
            if glyph:
                for i, bit in enumerate(glyph):
                    if bit == "1":
                        gx, gy = x + (i % 3) * scale, y + (i // 3) * scale
                        self.rect(gx, gy, gx + scale - 1, gy + scale - 1, color)
            x += 4 * scale

    def png(self) -> bytes:
        def chunk(tag, data):
            body = tag + data
            return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

        raw = b"".join(b"\x00" + bytes(self.px[y * self.w * 3:(y + 1) * self.w * 3]) for y in range(self.h))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def render(candles: list[Candle], width: int = 900, height: int = 440, bars: int = 120) -> bytes:
    canvas = Canvas(width, height)
    view = candles[-bars:]
    if not view:
        return canvas.png()
    closes = [c.close for c in candles]
    overlays = [(ind.ema(closes, 20), EMA20), (ind.ema(closes, 50), EMA50), (ind.vwap(candles), VWAP)]
    lo, hi = min(c.low for c in view), max(c.high for c in view)
    pad = (hi - lo) * 0.05 or hi * 0.001 or 1.0
    lo, hi = lo - pad, hi + pad
    plot_w, price_h, vol_top = width - 80, int(height * 0.78), int(height * 0.8)

    def y(price):
        return int((hi - price) / (hi - lo) * (price_h - 1))

    for i in range(6):
        level = hi - (hi - lo) * i / 5
        yy = y(level)
        canvas.line(0, yy, plot_w, yy, GRID)
        decimals = 2 if level >= 100 else 4 if level >= 1 else 6
        canvas.text(plot_w + 6, max(0, min(height - 10, yy - 5)), f"{level:.{decimals}f}")
    step = plot_w / len(view)
    body = max(1, int(step * 0.35))
    max_vol = max(c.volume for c in view) or 1.0
    for i, c in enumerate(view):
        x = int(i * step + step / 2)
        color = UP if c.close >= c.open else DOWN
        canvas.line(x, y(c.high), x, y(c.low), color)
        top, bottom = sorted((y(c.open), y(c.close)))
        canvas.rect(x - body, top, x + body, max(bottom, top), color)
        vh = int(c.volume / max_vol * (height - vol_top - 2))
        canvas.rect(x - body, height - 1 - vh, x + body, height - 1, color)
    offset = len(candles) - len(view)
    for series, color in overlays:
        prev = None
        for i in range(len(view)):
            v = series[offset + i]
            if v is None or not lo <= v <= hi:
                prev = None
                continue
            point = (int(i * step + step / 2), y(v))
            if prev:
                canvas.line(*prev, *point, color)
            prev = point
    return canvas.png()
