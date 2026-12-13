"""Fills MarketData from REST backfill and routed WebSocket streams."""
from __future__ import annotations

import asyncio
import logging

from ..domain import Candle, SymbolInfo
from ..net.rest import BinanceClient, BinanceError
from ..net.ws import Stream, build_urls
from ..util import D, now_ms
from .data import MarketData

log = logging.getLogger(__name__)
TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1d")


class MarketFeed:
    def __init__(self, client: BinanceClient, market: MarketData, env: str, ws_url: str,
                 on_candle=None, on_price=None, on_trade=None):
        self.client, self.market, self.env, self.ws_url = client, market, env, ws_url
        self.on_candle, self.on_price, self.on_trade = on_candle, on_price, on_trade
        self.symbols: list[str] = []
        self.streams: list[Stream] = []
        self._lock = asyncio.Lock()

    async def refresh_exchange_info(self) -> None:
        info = await self.client.exchange_info()
        symbols = {s["symbol"]: SymbolInfo.from_exchange_info(s) for s in info["symbols"]}
        self.market.symbols = symbols
        self.market.symbols_ts = now_ms()

    async def backfill(self, symbol: str, limit: int = 500) -> None:
        for tf in TIMEFRAMES:
            try:
                rows = await self.client.klines(symbol, tf, limit=limit)
            except BinanceError as exc:
                log.warning("klines %s %s failed: %s", symbol, tf, exc)
                continue
            for row in rows:
                candle = Candle.from_rest(row)
                if candle.close_time < now_ms():
                    self.market.add_candle(symbol, tf, candle)
        await self.poll_symbol(symbol)

    async def poll_symbol(self, symbol: str) -> None:
        """REST-only data: depth snapshot, funding, open interest, long/short ratio."""
        m = self.market
        for name, call in (("depth", self._depth), ("premium", self._premium),
                           ("oi", self._open_interest), ("ls", self._long_short)):
            try:
                await call(symbol)
            except Exception as exc:  # each block is optional and labelled when missing
                log.debug("%s %s unavailable: %s", name, symbol, exc)
        if symbol not in m.funding:
            log.warning("no funding data for %s", symbol)

    async def _depth(self, symbol):
        d = await self.client.depth(symbol, 20)
        self.market.set_book(symbol, d["bids"], d["asks"])

    async def _premium(self, symbol):
        p = await self.client.premium_index(symbol)
        self.market.set_mark(symbol, p["markPrice"])
        self.market.index[symbol] = D(p["indexPrice"])
        self.market.funding[symbol] = {"rate": p["lastFundingRate"],
                                       "next_time": int(p["nextFundingTime"])}

    async def _open_interest(self, symbol):
        rows = await self.client.open_interest_hist(symbol)
        self.market.open_interest[symbol] = [(int(r["timestamp"]), float(r["sumOpenInterest"])) for r in rows]

    async def _long_short(self, symbol):
        rows = await self.client.long_short_ratio(symbol)
        if rows:
            self.market.long_short[symbol] = float(rows[-1]["longShortRatio"])

    def stream_names(self) -> list[str]:
        names = []
        for s in (x.lower() for x in self.symbols):
            names += [f"{s}@depth20@100ms", f"{s}@bookTicker", f"{s}@aggTrade", f"{s}@markPrice@1s",
                      f"{s}@forceOrder"]
            names += [f"{s}@kline_{tf}" for tf in TIMEFRAMES]
        return names

    async def watch(self, symbols: list[str]) -> None:
        async with self._lock:
            wanted = sorted(set(symbols))
            if wanted == self.symbols:
                return
            new = [s for s in wanted if s not in self.symbols]
            await asyncio.gather(*(self.backfill(s) for s in new))
            self.symbols = wanted
            await self.stop()
            for index, (cat, url) in enumerate(build_urls(self.ws_url, self.stream_names())):
                async def factory(u=url):
                    return u

                stream = Stream(self.env, factory, self.handle, f"{cat}-{index}", self._heal)
                stream.start()
                self.streams.append(stream)

    async def _heal(self) -> None:
        """Fill candle gaps left by a disconnect."""
        for symbol in list(self.symbols):
            for tf in ("1m", "15m", "1h"):
                try:
                    for row in await self.client.klines(symbol, tf, limit=20):
                        candle = Candle.from_rest(row)
                        if candle.close_time < now_ms():
                            self.market.add_candle(symbol, tf, candle)
                except Exception as exc:
                    log.debug("heal %s %s: %s", symbol, tf, exc)

    async def stop(self) -> None:
        await asyncio.gather(*(s.stop() for s in self.streams))
        self.streams = []

    @property
    def connected(self) -> bool:
        return bool(self.streams) and all(s.connected for s in self.streams)

    async def handle(self, message: dict) -> None:
        data = message.get("data", message)
        stream = message.get("stream", "")
        event = data.get("e")
        symbol = data.get("s") or data.get("o", {}).get("s")
        if not symbol:
            return
        m, now = self.market, now_ms()
        if event == "depthUpdate" or "@depth" in stream:
            m.set_book(symbol, data.get("b", []), data.get("a", []), now)
        elif event == "bookTicker" or "@bookTicker" in stream:
            book = m.books.get(symbol)
            bid, ask = (D(data["b"]), D(data["B"])), (D(data["a"]), D(data["A"]))
            if book:
                book.bids = [bid] + [x for x in book.bids if x[0] < bid[0]]
                book.asks = [ask] + [x for x in book.asks if x[0] > ask[0]]
                book.ts = now
            else:
                m.set_book(symbol, [bid], [ask], now)
        elif event == "aggTrade":
            price, qty = D(data["p"]), D(data["q"])
            side = "SELL" if data.get("m") else "BUY"
            m.tape[symbol].append({"ts": int(data["T"]), "side": side, "price": str(price), "qty": str(qty)})
            m.lasts[symbol] = (price, now)
            if self.on_trade:
                await self.on_trade(symbol, price, qty, side)
        elif event == "markPriceUpdate":
            m.set_mark(symbol, data["p"], now)
            if data.get("i"):
                m.index[symbol] = D(data["i"])
            m.funding[symbol] = {"rate": data.get("r", "0"), "next_time": int(data.get("T", 0))}
            if self.on_price:
                await self.on_price(symbol)
        elif event == "forceOrder":
            o = data["o"]
            m.liquidations[symbol].append({"ts": int(o["T"]), "side": o["S"], "price": o["ap"], "qty": o["q"]})
        elif event == "kline":
            k = data["k"]
            candle = Candle(int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"]),
                            float(k["v"]), int(k["T"]), float(k.get("V", 0)))
            if k["x"]:
                m.forming.pop((symbol, k["i"]), None)
                if m.add_candle(symbol, k["i"], candle) and self.on_candle:
                    await self.on_candle(symbol, k["i"], candle)
            else:
                m.forming[(symbol, k["i"])] = candle
