"""Synthetic market data and plans. Used only by the preflight self-test and the test suite.

Everything here is invented; nothing is read from or sent to an exchange.
"""
from __future__ import annotations

import math

from ..domain import Candle, SymbolInfo, TradePlan
from ..market.data import MarketData
from ..util import D, TF_MS, iso, now_ms

SYM = "TESTUSDT"


def symbol_info(symbol=SYM, **kw) -> SymbolInfo:
    base = dict(symbol=symbol, status="TRADING", contract_type="PERPETUAL", quote="USDT", onboard_date=0,
                tick=D("0.01"), step=D("0.001"), min_qty=D("0.001"), max_qty=D("10000"),
                market_step=D("0.001"), market_min_qty=D("0.001"), market_max_qty=D("5000"),
                min_notional=D("5"), percent_up=D("1.1"), percent_down=D("0.9"))
    base.update(kw)
    return SymbolInfo(**base)


def candles(tf: str, n: int = 200, price: float = 100.0, end: int | None = None) -> list[Candle]:
    step = TF_MS[tf]
    end = (end or now_ms()) // step * step
    out = []
    for i in range(n):
        start = end - (n - i) * step
        base = price + math.sin(i / 7) * 0.8
        out.append(Candle(start, base, base + 0.6, base - 0.6, base + math.cos(i / 7) * 0.2, 100.0,
                          start + step - 1, 50.0))
    return out


def set_price(market: MarketData, price, symbol=SYM, depth="1000") -> None:
    p = D(price)
    market.set_mark(symbol, p)
    market.lasts[symbol] = (p, now_ms())
    tick = D("0.01")
    market.set_book(symbol, [(p - tick, D(depth)), (p - 2 * tick, D(depth))],
                    [(p + tick, D(depth)), (p + 2 * tick, D(depth))])


def make_market(*symbols) -> MarketData:
    market = MarketData()
    for symbol in symbols or (SYM,):
        market.symbols[symbol] = symbol_info(symbol)
        for tf in ("1m", "5m", "15m", "1h", "4h", "1d"):
            for c in candles(tf):
                market.add_candle(symbol, tf, c)
        set_price(market, "100", symbol)
        market.funding[symbol] = {"rate": "0.0001", "next_time": now_ms() + 3_600_000}
    return market


def plan(symbol=SYM, direction="LONG", **kw) -> TradePlan:
    long = direction == "LONG"
    base = dict(
        plan_id=kw.pop("plan_id", "p1"), decision_id="d1", setup="AGENT", regime="TREND_UP", symbol=symbol,
        direction=direction, trigger={"type": "MARKET", "timeframe": "15m", "price": 100},
        entry_zone=[99.5, 100.5], stop_loss=95 if long else 105,
        take_profits=[{"r": None, "price": 106 if long else 94, "close_pct": 30},
                      {"r": None, "price": 112 if long else 88, "close_pct": 30}],
        trail={"mode": "ATR", "atr_mult": 2.5}, margin_pct=50.0, leverage=5, invalidation=[],
        valid_until=iso(now_ms() + 3_600_000), time_stop_bars=0, confidence=0.6, size_reason="test",
        thesis="test", evidence=[])
    base.update(kw)
    return TradePlan(**base)
