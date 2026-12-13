"""In-memory market state shared by the fast loop, the agents and the dashboard."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from decimal import Decimal

from ..domain import Candle, SymbolInfo
from ..util import D, TF_MS, now_ms

MAX_CANDLES = 600


@dataclass
class Book:
    bids: list[tuple[Decimal, Decimal]] = field(default_factory=list)
    asks: list[tuple[Decimal, Decimal]] = field(default_factory=list)
    ts: int = 0

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0][0] if self.asks else None

    @property
    def spread_bps(self) -> Decimal | None:
        if not self.bids or not self.asks:
            return None
        mid = (self.bids[0][0] + self.asks[0][0]) / 2
        return (self.asks[0][0] - self.bids[0][0]) / mid * 10_000


class MarketData:
    def __init__(self, clock=now_ms):
        self.clock = clock
        self.symbols: dict[str, SymbolInfo] = {}
        self.symbols_ts = 0
        self.candles: dict[tuple[str, str], list[Candle]] = defaultdict(list)
        self.forming: dict[tuple[str, str], Candle] = {}
        self.books: dict[str, Book] = {}
        self.marks: dict[str, tuple[Decimal, int]] = {}
        self.index: dict[str, Decimal] = {}
        self.lasts: dict[str, tuple[Decimal, int]] = {}
        self.funding: dict[str, dict] = {}
        self.open_interest: dict[str, list[tuple[int, float]]] = {}
        self.long_short: dict[str, float] = {}
        self.ticker: dict[str, dict] = {}
        self.tape: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))
        self.liquidations: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))

    def add_candle(self, symbol: str, tf: str, candle: Candle) -> bool:
        """Store a closed candle. Returns False for duplicates or out-of-order data."""
        series = self.candles[(symbol, tf)]
        if series and candle.open_time <= series[-1].open_time:
            if candle.open_time == series[-1].open_time:
                series[-1] = candle
            return False
        series.append(candle)
        if len(series) > MAX_CANDLES:
            del series[: len(series) - MAX_CANDLES]
        return True

    def closed(self, symbol: str, tf: str) -> list[Candle]:
        now = self.clock()
        return [c for c in self.candles.get((symbol, tf), []) if c.close_time < now]

    def mark(self, symbol: str) -> Decimal | None:
        item = self.marks.get(symbol)
        return item[0] if item else None

    def last(self, symbol: str) -> Decimal | None:
        item = self.lasts.get(symbol)
        return item[0] if item else self.mark(symbol)

    def set_mark(self, symbol: str, price, ts: int | None = None) -> None:
        self.marks[symbol] = (D(price), ts or self.clock())

    def set_book(self, symbol: str, bids, asks, ts: int | None = None) -> None:
        self.books[symbol] = Book([(D(p), D(q)) for p, q in bids if float(q) > 0],
                                  [(D(p), D(q)) for p, q in asks if float(q) > 0], ts or self.clock())

    def age_s(self, symbol: str) -> float:
        """Age of the older of the mark and order-book feeds; infinite when either is missing."""
        book, mark = self.books.get(symbol), self.marks.get(symbol)
        if not book or not mark or not book.bids or not book.asks:
            return float("inf")
        return max(0, self.clock() - min(book.ts, mark[1])) / 1000

    def candle_fresh(self, symbol: str, tf: str) -> bool:
        series = self.closed(symbol, tf)
        return bool(series) and self.clock() - series[-1].close_time < 2 * TF_MS[tf]
