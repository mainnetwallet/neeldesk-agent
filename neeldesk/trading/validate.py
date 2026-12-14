"""The one central order-validation module.

It never changes the agent's size, leverage, stop or targets. The only adjustment is rounding to
tick and step size (quantity rounds down). Anything that cannot work is rejected with a reason.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..config import Settings
from ..domain import LONG, SymbolInfo, TradePlan
from ..market.data import MarketData
from ..util import D, floor_step, round_tick
from .base import BUY, SymbolRules

MIN_HISTORY = 60


class Rejection(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


@dataclass
class Sizing:
    qty: Decimal
    entry_ref: Decimal
    notional: Decimal
    margin: Decimal
    fee: Decimal
    leverage: int
    stop: Decimal
    liq_price: Decimal
    loss_at_stop: Decimal
    targets: list[tuple[Decimal, Decimal]]  # (price, qty)


def liquidation_price(direction: str, entry: Decimal, qty: Decimal, margin: Decimal, mmr: Decimal,
                      cum: Decimal = Decimal(0)) -> Decimal:
    """Isolated, one-way: (WB + cum - side*qty*EP) / (qty*MMR - side*qty)."""
    side = 1 if direction == LONG else -1
    denominator = qty * mmr - side * qty
    if denominator == 0:
        return Decimal(0)
    return max(Decimal(0), (margin + cum - side * qty * entry) / denominator)


def check_plan_shape(plan: TradePlan) -> None:
    lo, hi = plan.zone
    stop = D(plan.stop_loss)
    if min(lo, stop, D(plan.trigger.price) if plan.trigger.type != "MARKET" else lo) <= 0:
        raise Rejection("BAD_PRICE", "prices must be positive")
    long = plan.direction == LONG
    if (long and stop >= lo) or (not long and stop <= hi):
        raise Rejection("WRONG_SIDE_STOP", f"stop {stop} is not beyond the entry zone {lo}-{hi}")
    reference = plan.entry_reference()
    for price, _ in plan.target_prices(reference):
        if (long and price <= hi) or (not long and price >= lo):
            raise Rejection("WRONG_SIDE_TARGET", f"target {price} is not beyond the entry zone")
    if sum(tp.close_pct for tp in plan.take_profits) > 100.000001:
        raise Rejection("TARGETS_OVER_100", "take-profit percentages add to more than 100")
    if plan.margin_pct <= 0:
        raise Rejection("BAD_SIZE", "margin_pct must be positive")
    if plan.leverage < 1:
        raise Rejection("BAD_LEVERAGE", "leverage must be at least 1")


def check_symbol(symbol: str, market: MarketData, s: Settings) -> SymbolInfo:
    info = market.symbols.get(symbol)
    if not info or not info.tradable:
        raise Rejection("NOT_TRADABLE", f"{symbol} is not a trading USDT perpetual")
    if info.tick <= 0 or info.step <= 0 or info.min_qty <= 0:
        raise Rejection("NO_FILTERS", f"exchange filters for {symbol} are unavailable")
    for tf in ("15m", "1h", "4h"):
        if len(market.closed(symbol, tf)) < MIN_HISTORY:
            raise Rejection("NO_HISTORY", f"not enough {tf} candles for {symbol}")
    if not market.candle_fresh(symbol, "15m"):
        raise Rejection("STALE_DATA", "15m candles are stale")
    if market.age_s(symbol) > s.data_max_age_s:
        raise Rejection("STALE_DATA", f"market or order-book feed older than {s.data_max_age_s}s")
    if symbol not in market.funding:
        raise Rejection("NO_FUNDING", f"funding data for {symbol} is unavailable")
    return info


def check_entry_market(plan: TradePlan, market: MarketData, s: Settings) -> Decimal:
    """Spread and entry zone at the moment of execution. Returns the current touch price."""
    book = market.books[plan.symbol]
    spread = book.spread_bps
    if spread is None or spread > s.exec_max_spread_bps:
        raise Rejection("SPREAD", f"spread {spread} bps is above {s.exec_max_spread_bps}")
    price = book.best_ask if plan.direction == LONG else book.best_bid
    lo, hi = plan.zone
    if not lo <= price <= hi:
        raise Rejection("OUTSIDE_ZONE", f"price {price} is outside entry zone {lo}-{hi}")
    return price


def entry_limit(plan: TradePlan, info: SymbolInfo) -> Decimal:
    """Far edge of the zone, rounded inwards to the tick."""
    lo, hi = plan.zone
    if plan.direction == LONG:
        return floor_step(hi, info.tick)
    return floor_step(lo, info.tick) if floor_step(lo, info.tick) == lo else floor_step(lo, info.tick) + info.tick


def split_targets(qty: Decimal, targets: list[tuple[Decimal, Decimal]], info: SymbolInfo,
                  entry: Decimal) -> list[tuple[Decimal, Decimal]]:
    """Partial targets and the remainder must each be valid orders, otherwise use a single exit."""
    if not targets:
        return []
    step = info.qty_step()

    def valid(q: Decimal, price: Decimal) -> bool:
        return q >= max(info.min_qty, info.market_min_qty) and q * price >= info.min_notional

    parts, used = [], Decimal(0)
    total_pct = sum(p for _, p in targets)
    for i, (price, pct) in enumerate(targets):
        price = round_tick(price, info.tick)
        if total_pct >= Decimal("99.999") and i == len(targets) - 1:
            q = qty - used
        else:
            q = floor_step(qty * pct / 100, step)
        parts.append((price, q))
        used += q
    remainder = qty - used
    if all(valid(q, p) for p, q in parts) and (remainder == 0 or valid(remainder, entry)):
        return parts
    return [(round_tick(targets[0][0], info.tick), qty)]


def size_order(plan: TradePlan, info: SymbolInfo, rules: SymbolRules, *, equity: Decimal,
               available: Decimal, entry_ref: Decimal, qty: Decimal | None = None) -> Sizing:
    """Turn margin_pct and leverage into a quantity, or reject."""
    if equity <= 0:
        raise Rejection("NO_EQUITY", "book equity is zero")
    leverage = plan.leverage
    step = info.qty_step()
    if qty is None:
        qty = floor_step(equity * D(plan.margin_pct) / 100 * leverage / entry_ref, step)
    minimum = info.min_valid_qty(entry_ref)
    if qty < minimum:
        raise Rejection("BELOW_MINIMUM",
                        f"size {qty * entry_ref:.4f} USDT is below the minimum order {minimum * entry_ref:.4f} USDT")
    max_qty = info.market_max_qty or info.max_qty
    if max_qty and qty > max_qty:
        raise Rejection("ABOVE_MAX_QTY", f"quantity {qty} exceeds the exchange maximum {max_qty}")
    notional = qty * entry_ref
    bracket = rules.bracket(notional)
    if bracket is None or leverage > bracket.max_leverage:
        limit = bracket.max_leverage if bracket else 0
        raise Rejection("LEVERAGE_BRACKET", f"leverage {leverage} exceeds the bracket maximum {limit}")
    margin, fee = notional / leverage, notional * rules.taker
    if margin + fee > available:
        raise Rejection("INSUFFICIENT_MARGIN", f"needs {margin + fee:.4f} USDT, available {available:.4f}")
    stop = round_tick(D(plan.stop_loss), info.tick)
    liq = liquidation_price(plan.direction, entry_ref, qty, margin, bracket.mmr, bracket.cum)
    long = plan.direction == LONG
    if (long and stop <= liq) or (not long and liq > 0 and stop >= liq):
        raise Rejection("STOP_BEYOND_LIQUIDATION", f"stop {stop} is at or beyond liquidation {liq:.8f}")
    loss = abs(entry_ref - stop) * qty + notional * rules.taker + stop * qty * rules.taker
    targets = split_targets(qty, plan.target_prices(entry_ref), info, entry_ref)
    return Sizing(qty, entry_ref, notional, margin, fee, leverage, stop, liq, loss, targets)


def check_percent_price(price: Decimal, mark: Decimal, info: SymbolInfo, side: str) -> None:
    if side == BUY and info.percent_up and price > mark * info.percent_up:
        raise Rejection("PERCENT_PRICE", "limit price is above the exchange's price band")
    if side != BUY and info.percent_down and price < mark * info.percent_down:
        raise Rejection("PERCENT_PRICE", "limit price is below the exchange's price band")
