"""Universe: USDT perpetuals filtered by volume, spread and listing age, then ranked."""
from __future__ import annotations

import logging

from ..config import Settings
from ..util import D, now_ms
from .data import MarketData

log = logging.getLogger(__name__)


def rank_universe(market: MarketData, tickers: list[dict], books: list[dict], s: Settings) -> list[dict]:
    spreads = {}
    for b in books:
        bid, ask = D(b["bidPrice"]), D(b["askPrice"])
        if bid > 0 and ask >= bid:
            spreads[b["symbol"]] = (ask - bid) / ((ask + bid) / 2) * 10_000
    rows = []
    for t in tickers:
        info = market.symbols.get(t["symbol"])
        if not info or not info.tradable:
            continue
        volume = D(t.get("quoteVolume", "0"))
        spread = spreads.get(t["symbol"])
        age_days = (now_ms() - info.onboard_date) / 86_400_000
        if volume < s.min_quote_volume or spread is None or spread > s.max_spread_bps:
            continue
        if age_days < s.min_listing_age_days:
            continue
        last = D(t["lastPrice"])
        if last <= 0:
            continue
        swing = (D(t["highPrice"]) - D(t["lowPrice"])) / last
        score = float(volume) ** 0.5 * float(swing)
        rows.append({"symbol": t["symbol"], "quote_volume": str(volume), "spread_bps": round(float(spread), 3),
                     "change_pct": float(t.get("priceChangePercent", 0)), "range_pct": round(float(swing) * 100, 3),
                     "age_days": int(age_days), "last": str(last), "score": score,
                     "min_order_notional": str(info.min_order_notional(last))})
    rows.sort(key=lambda r: r["score"], reverse=True)
    return rows


class Scanner:
    def __init__(self, client, market: MarketData, settings: Settings):
        self.client, self.market, self.settings = client, market, settings
        self.rows: list[dict] = []
        self.ts = 0

    async def scan(self) -> list[str]:
        tickers = await self.client.tickers_24h()
        books = await self.client.book_tickers()
        for t in tickers:
            self.market.ticker[t["symbol"]] = t
        self.rows = rank_universe(self.market, tickers, books, self.settings)
        self.ts = now_ms()
        return [r["symbol"] for r in self.rows[: self.settings.scanner_top_n]]
