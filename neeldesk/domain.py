"""Shared types: candles, symbol filters, the Trade Plan and state names."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .util import D, ceil_step

PAPER, LIVE = "PAPER", "LIVE"
LONG, SHORT = "LONG", "SHORT"
SETUPS = ("S0", "S1", "S2", "S3", "S4", "AGENT")

# Plan states (DETECTED and MEETING live on the meeting record).
ARMED, ENTERING, OPEN, CLOSED, REVIEWED = "ARMED", "ENTERING", "OPEN", "CLOSED", "REVIEWED"
REJECTED, EXPIRED, INVALIDATED = "REJECTED", "EXPIRED", "INVALIDATED"
ACTIVE_STATES = (ARMED, ENTERING, OPEN)
TRANSITIONS = {
    ARMED: {ENTERING, REJECTED, EXPIRED, INVALIDATED},
    ENTERING: {OPEN, ARMED, REJECTED, EXPIRED, INVALIDATED, CLOSED},
    OPEN: {CLOSED},
    CLOSED: {REVIEWED},
}

# Protection states.
NONE, UNPROTECTED, PROTECTION_PENDING, PROTECTED, EXITING = (
    "NONE", "UNPROTECTED", "PROTECTION_PENDING", "PROTECTED", "EXITING")


@dataclass(frozen=True)
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int
    taker_buy: float = 0.0

    @classmethod
    def from_rest(cls, k: list) -> "Candle":
        return cls(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]),
                   int(k[6]), float(k[9]) if len(k) > 9 else 0.0)


@dataclass(frozen=True)
class SymbolInfo:
    symbol: str
    status: str
    contract_type: str
    quote: str
    onboard_date: int
    tick: Decimal
    step: Decimal
    min_qty: Decimal
    max_qty: Decimal
    market_step: Decimal
    market_min_qty: Decimal
    market_max_qty: Decimal
    min_notional: Decimal
    percent_up: Decimal
    percent_down: Decimal

    @property
    def tradable(self) -> bool:
        return self.status == "TRADING" and self.contract_type == "PERPETUAL" and self.quote == "USDT"

    def qty_step(self, market: bool = True) -> Decimal:
        return max(self.step, self.market_step) if market else self.step

    def min_valid_qty(self, price: Decimal) -> Decimal:
        """Smallest order that satisfies both min quantity and min notional, rounded up to step."""
        step = self.qty_step()
        qty = max(self.min_qty, self.market_min_qty, self.min_notional / price)
        return ceil_step(qty, step)

    def min_order_notional(self, price: Decimal) -> Decimal:
        return self.min_valid_qty(price) * price

    @classmethod
    def from_exchange_info(cls, s: dict) -> "SymbolInfo":
        f = {x["filterType"]: x for x in s.get("filters", [])}
        lot, mlot = f.get("LOT_SIZE", {}), f.get("MARKET_LOT_SIZE", {})
        pct = f.get("PERCENT_PRICE", {})
        return cls(
            symbol=s["symbol"], status=s.get("status", ""), contract_type=s.get("contractType", ""),
            quote=s.get("quoteAsset", ""), onboard_date=int(s.get("onboardDate", 0)),
            tick=D(f.get("PRICE_FILTER", {}).get("tickSize", "0")),
            step=D(lot.get("stepSize", "0")), min_qty=D(lot.get("minQty", "0")),
            max_qty=D(lot.get("maxQty", "0")), market_step=D(mlot.get("stepSize", "0")),
            market_min_qty=D(mlot.get("minQty", "0")), market_max_qty=D(mlot.get("maxQty", "0")),
            min_notional=D(f.get("MIN_NOTIONAL", {}).get("notional", "0")),
            percent_up=D(pct.get("multiplierUp", "0")), percent_down=D(pct.get("multiplierDown", "0")),
        )


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Trigger(_Strict):
    type: Literal["CLOSE_ABOVE", "CLOSE_BELOW", "LIMIT_TOUCH", "STOP_ENTRY", "MARKET"]
    timeframe: Literal["1m", "5m", "15m", "1h", "4h", "1d"]
    price: float


class TakeProfit(_Strict):
    r: float | None
    price: float | None
    close_pct: float = Field(gt=0, le=100)


class Trail(_Strict):
    mode: Literal["ATR", "CHANNEL", "NONE"]
    atr_mult: float


class Invalidation(_Strict):
    type: Literal["CLOSE_ABOVE", "CLOSE_BELOW", "PRICE_ABOVE", "PRICE_BELOW"]
    timeframe: Literal["1m", "5m", "15m", "1h", "4h", "1d"]
    price: float


class TradePlan(_Strict):
    plan_id: str
    decision_id: str
    setup: Literal["S0", "S1", "S2", "S3", "S4", "AGENT"]
    regime: str
    symbol: str
    direction: Literal["LONG", "SHORT"]
    trigger: Trigger
    entry_zone: list[float] = Field(min_length=2, max_length=2)
    stop_loss: float = Field(gt=0)
    take_profits: list[TakeProfit]
    trail: Trail
    margin_pct: float  # percent of the book's equity put up as margin (25 = 25%)
    leverage: int
    invalidation: list[Invalidation]
    valid_until: str
    time_stop_bars: int
    confidence: float
    size_reason: str
    thesis: str
    evidence: list[str]

    @property
    def zone(self) -> tuple[Decimal, Decimal]:
        a, b = D(self.entry_zone[0]), D(self.entry_zone[1])
        return (min(a, b), max(a, b))

    def entry_reference(self) -> Decimal:
        """Worst acceptable fill price: the far edge of the entry zone."""
        lo, hi = self.zone
        return hi if self.direction == LONG else lo

    def target_prices(self, entry: Decimal) -> list[tuple[Decimal, Decimal]]:
        """(price, close_pct) pairs ordered from the nearest target."""
        risk = abs(entry - D(self.stop_loss))
        sign = 1 if self.direction == LONG else -1
        out = []
        for tp in self.take_profits:
            if tp.price is not None:
                price = D(tp.price)
            elif tp.r is not None:
                price = entry + sign * D(tp.r) * risk
            else:
                continue
            out.append((price, D(tp.close_pct)))
        return sorted(out, key=lambda x: sign * x[0])
