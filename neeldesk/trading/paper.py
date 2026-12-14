"""PAPER: a simulated exchange behind the Executor interface. Conservative by design.

See DECISIONS.md "PAPER fill model".
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

from ..config import Settings
from ..domain import LONG
from ..market.data import MarketData
from ..util import D, fmt, now_ms
from .base import (BUY, SELL, STOP_MARKET, Account, Bracket, Executor, Fill, OpenOrder, OrderRejected,
                   OrderResult, Position, SymbolRules)
from .validate import liquidation_price

log = logging.getLogger(__name__)
ASSUMED_BRACKETS = [Bracket(Decimal("1e12"), 20, Decimal("0.025"))]
EIGHT_HOURS = 8 * 3_600_000


def walk(levels: list[tuple[Decimal, Decimal]], side: str, qty: Decimal, limit: Decimal | None,
         beyond_bps: Decimal) -> tuple[Decimal, Decimal]:
    """(filled quantity, average price) from consuming visible depth."""
    left, value = qty, Decimal(0)
    last = None
    for price, size in levels:
        if limit is not None and (price > limit if side == BUY else price < limit):
            break
        take = min(left, size)
        value += take * price
        left -= take
        last = price
        if left <= 0:
            break
    if left > 0 and limit is None and last is not None:
        worse = last * (1 + (beyond_bps if side == BUY else -beyond_bps) / 10_000)
        value += left * worse
        left = Decimal(0)
    filled = qty - left
    return filled, (value / filled if filled else Decimal(0))


class PaperExecutor(Executor):
    book = "PAPER"

    def __init__(self, store, market: MarketData, settings: Settings, *, client=None,
                 rules_provider=None, clock=now_ms):
        self.store, self.market, self.s, self.client, self.clock = store, market, settings, client, clock
        self.rules_provider = rules_provider
        self.wallet = settings.paper_start_balance
        self.pos: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}  # resting limits and triggers
        self.done: dict[str, dict] = {}    # final state of every order id
        self.seq = 0
        self.seen_ms = 0
        self.on_change = None  # async callback(symbol)
        self._lock = asyncio.Lock()

    # ---- persistence -----------------------------------------------------------------------------
    async def load(self) -> None:
        doc = await self.store.get("kv", "paper_state")
        if not doc:
            await self._save()
            return
        self.wallet, self.seq, self.seen_ms = D(doc["wallet"]), doc["seq"], doc.get("seen_ms", 0)
        self.pos, self.orders, self.done = doc["pos"], doc["orders"], doc["done"]

    async def _save(self) -> None:
        if len(self.done) > 500:
            for key in list(self.done)[:-500]:
                del self.done[key]
        await self.store.put("kv", "paper_state", {
            "wallet": self.wallet, "seq": self.seq, "pos": self.pos, "orders": self.orders,
            "done": self.done, "seen_ms": self.seen_ms})

    async def reset(self, balance: Decimal) -> None:
        self.wallet, self.pos, self.orders, self.done = balance, {}, {}, {}
        await self._save()

    async def _changed(self, symbol: str) -> None:
        if self.on_change:
            await self.on_change(symbol)

    # ---- queries ---------------------------------------------------------------------------------
    def _unrealized(self, symbol: str, p: dict) -> tuple[Decimal, Decimal]:
        mark = self.market.mark(symbol) or D(p["entry"])
        return (mark - D(p["entry"])) * D(p["qty"]), mark

    async def account(self) -> Account:
        unreal = sum((self._unrealized(s, p)[0] for s, p in self.pos.items()), Decimal(0))
        locked = sum((D(p["margin"]) for p in self.pos.values()), Decimal(0))
        resting = sum((D(o.get("margin", "0")) for o in self.orders.values()), Decimal(0))
        return Account(self.wallet, self.wallet + unreal, max(Decimal(0), self.wallet - locked - resting), unreal)

    async def positions(self) -> dict[str, Position]:
        out = {}
        for symbol, p in self.pos.items():
            unreal, mark = self._unrealized(symbol, p)
            out[symbol] = Position(symbol, D(p["qty"]), D(p["entry"]), mark, unreal, D(p["liq"]), D(p["margin"]))
        return out

    async def open_orders(self) -> list[OpenOrder]:
        return [OpenOrder(o["symbol"], cid, o["algo"], o["type"], o["side"], D(o["qty"]), D(o["price"]),
                          o["status"]) for cid, o in self.orders.items()]

    async def rules(self, symbol: str) -> SymbolRules:
        if self.rules_provider:
            rules = await self.rules_provider(symbol)
            if rules:
                return rules
        return SymbolRules(ASSUMED_BRACKETS, self.s.default_taker_fee, self.s.default_maker_fee, assumed=True)

    async def prepare(self, symbol: str, leverage: int) -> None:
        self.orders_leverage = getattr(self, "orders_leverage", {})
        self.orders_leverage[symbol] = leverage

    async def get_order(self, symbol, cid, algo=False) -> OrderResult | None:
        o = self.orders.get(cid) or self.done.get(cid)
        if not o:
            return None
        return OrderResult(cid, o["status"], D(o.get("filled", "0")), D(o.get("avg", "0")))

    async def fills(self, symbol: str, since_ms: int) -> list[Fill]:
        rows = await self.store.find("paper_fills", {"symbol": symbol}, since=since_ms, limit=5000,
                                     newest_first=False)
        return [Fill(r["fill_id"], r["symbol"], r["side"], D(r["qty"]), D(r["price"]), D(r["fee"]), r["ts"],
                     r["client_id"], D(r["price_opt"]), D(r["price_pess"])) for r in rows]

    async def funding_paid(self, symbol: str, since_ms: int) -> Decimal:
        rows = await self.store.find("paper_funding", {"symbol": symbol}, since=since_ms, limit=5000)
        return sum((D(r["paid"]) for r in rows), Decimal(0))

    # ---- execution -------------------------------------------------------------------------------
    def _quote(self, symbol: str, side: str, qty: Decimal, limit: Decimal | None):
        book = self.market.books.get(symbol)
        slip = self.s.paper_pessimistic_slippage_bps
        stale = not book or self.clock() - book.ts > self.s.data_max_age_s * 1000
        levels = [] if stale else (book.asks if side == BUY else book.bids)
        if levels:
            filled, avg = walk(levels, side, qty, limit, slip)
            return filled, avg, levels[0][0]
        if limit is not None:
            return Decimal(0), Decimal(0), Decimal(0)
        mark = self.market.mark(symbol)
        if mark is None:
            return Decimal(0), Decimal(0), Decimal(0)
        # No usable book: a protective exit still happens, at mark with adverse slippage.
        price = mark * (1 + (slip if side == BUY else -slip) / 10_000)
        return qty, price, mark

    async def _apply(self, symbol: str, side: str, qty: Decimal, price: Decimal, cid: str | None,
                     fee_rate: Decimal, best: Decimal, leverage: int | None = None,
                     adverse: bool = True) -> None:
        sign = 1 if side == BUY else -1
        fee = price * qty * fee_rate
        p = self.pos.get(symbol)
        held = D(p["qty"]) if p else Decimal(0)
        closing = min(qty, abs(held)) if held * sign < 0 else Decimal(0)
        if closing:
            entry = D(p["entry"])
            self.wallet += (price - entry) * closing * (1 if held > 0 else -1)
            remaining = held + closing * sign
            p["margin"] = str(D(p["margin"]) * abs(remaining) / abs(held))
            p["qty"] = str(remaining)
        opening = qty - closing
        if opening > 0:
            lev = leverage or (p and p["leverage"]) or 1
            margin = price * opening / lev
            if p and D(p["qty"]) != 0:
                old = D(p["qty"])
                p["entry"] = str((D(p["entry"]) * abs(old) + price * opening) / (abs(old) + opening))
                p["qty"] = str(old + opening * sign)
                p["margin"] = str(D(p["margin"]) + margin)
            else:
                funding = self.market.funding.get(symbol, {})
                p = self.pos[symbol] = {
                    "qty": str(opening * sign), "entry": str(price), "margin": str(margin), "leverage": lev,
                    "liq": "0", "next_funding": funding.get("next_time") or self.clock() + EIGHT_HOURS,
                    "rate": str(funding.get("rate", "0"))}
            rules = await self.rules(symbol)
            bracket = rules.bracket(abs(D(p["qty"])) * D(p["entry"])) or ASSUMED_BRACKETS[0]
            direction = LONG if D(p["qty"]) > 0 else "SHORT"
            p["liq"] = str(liquidation_price(direction, D(p["entry"]), abs(D(p["qty"])), D(p["margin"]),
                                             bracket.mmr, bracket.cum))
        self.wallet -= fee
        if p and D(p["qty"]) == 0:
            self.pos.pop(symbol, None)
        self.seq += 1
        slip = self.s.paper_pessimistic_slippage_bps / 10_000
        ts = self.clock()
        pess = price * (1 + sign * slip) if adverse else price
        await self.store.put("paper_fills", f"P{self.seq:09d}", {
            "fill_id": f"P{self.seq:09d}", "symbol": symbol, "side": side, "qty": qty, "price": price,
            "fee": fee, "ts": ts, "client_id": cid, "price_opt": best or price, "price_pess": pess}, ts=ts)

    async def order(self, symbol, side, qty, cid, *, limit=None, reduce_only=False) -> OrderResult:
        if cid in self.done or cid in self.orders:
            raise OrderRejected("duplicate client order id")
        if self.s.paper_latency_ms:
            await asyncio.sleep(self.s.paper_latency_ms / 1000)
        async with self._lock:
            p = self.pos.get(symbol)
            if reduce_only:
                held = D(p["qty"]) if p else Decimal(0)
                if held == 0 or (held > 0) == (side == BUY):
                    raise OrderRejected("reduce-only order would not reduce a position")
                qty = min(qty, abs(held))
            rules = await self.rules(symbol)
            filled, avg, best = self._quote(symbol, side, qty, limit)
            leverage = getattr(self, "orders_leverage", {}).get(symbol)
            if filled and not reduce_only:
                need = avg * filled / (leverage or 1) + avg * filled * rules.taker
                if need > (await self.account()).available:
                    raise OrderRejected("margin is insufficient")
            status = "FILLED" if filled == qty else ("PARTIALLY_FILLED" if filled else "EXPIRED")
            if filled:
                await self._apply(symbol, side, filled, avg, cid, rules.taker, best, leverage)
            self.done[cid] = {"status": status if filled < qty else "FILLED", "filled": str(filled), "avg": str(avg)}
            await self._save()
        await self._changed(symbol)
        return OrderResult(cid, status, filled, avg)

    async def place_limit(self, symbol, side, qty, price, cid, *, margin=Decimal(0)) -> OrderResult:
        """Resting GTC limit order: fills only on trade-through, behind the estimated queue."""
        async with self._lock:
            book = self.market.books.get(symbol)
            levels = (book.bids if side == BUY else book.asks) if book else []
            ahead = sum((q for p, q in levels if p == price), Decimal(0)) * self.s.paper_queue_mult
            self.orders[cid] = {"symbol": symbol, "side": side, "type": "LIMIT", "algo": False,
                                "qty": str(qty), "price": str(price), "ahead": str(ahead), "filled": "0",
                                "avg": "0", "status": "NEW", "margin": str(margin)}
            await self._save()
        return OrderResult(cid, "NEW")

    async def place_trigger(self, symbol, side, qty, trigger, cid, kind) -> OrderResult:
        if cid in self.orders:
            return await self.get_order(symbol, cid, True)
        if cid in self.done:
            raise OrderRejected("duplicate client algo id")
        price = self._trigger_price(symbol)
        if price is not None and self._crossed(side, kind, price, trigger):
            raise OrderRejected("order would immediately trigger", would_trigger=True)
        async with self._lock:
            self.orders[cid] = {"symbol": symbol, "side": side, "type": kind, "algo": True, "qty": str(qty),
                                "price": str(trigger), "filled": "0", "avg": "0", "status": "NEW"}
            await self._save()
        return OrderResult(cid, "NEW")

    async def cancel(self, symbol, cid, algo=False) -> None:
        async with self._lock:
            o = self.orders.pop(cid, None)
            if o:
                o["status"] = "CANCELED"
                self.done[cid] = o
                await self._save()

    def _trigger_price(self, symbol: str) -> Decimal | None:
        if self.s.stop_working_type == "MARK_PRICE":
            return self.market.mark(symbol)
        return self.market.last(symbol)

    @staticmethod
    def _crossed(side: str, kind: str, price: Decimal, trigger: Decimal) -> bool:
        falling = (side == SELL) == (kind == STOP_MARKET)
        return price <= trigger if falling else price >= trigger

    # ---- market events ---------------------------------------------------------------------------
    async def on_mark(self, symbol: str) -> None:
        """Liquidation first, then triggers, then funding."""
        changed = False
        async with self._lock:
            mark = self.market.mark(symbol)
            price = self._trigger_price(symbol)
            p = self.pos.get(symbol)
            if p and mark is not None:
                held = D(p["qty"])
                stop_crossed_first = any(
                    o["symbol"] == symbol and o["type"] == STOP_MARKET and price is not None
                    and self._crossed(o["side"], o["type"], price, D(o["price"]))
                    for o in self.orders.values())
                liq = D(p["liq"])
                if liq > 0 and (mark <= liq if held > 0 else mark >= liq) and not stop_crossed_first:
                    await self._liquidate(symbol, p)
                    changed = True
            if price is not None:
                for cid, o in list(self.orders.items()):
                    if o["symbol"] != symbol or not o["algo"]:
                        continue
                    if not self._crossed(o["side"], o["type"], price, D(o["price"])):
                        continue
                    changed = True
                    await self._fire(cid, o)
            changed |= await self._fund(symbol)
            self.seen_ms = self.clock()
            if changed:
                await self._save()
        if changed:
            await self._changed(symbol)

    async def _fire(self, cid: str, o: dict, forced_price: Decimal | None = None) -> None:
        symbol, side = o["symbol"], o["side"]
        self.orders.pop(cid, None)
        p = self.pos.get(symbol)
        held = D(p["qty"]) if p else Decimal(0)
        qty = min(D(o["qty"]), abs(held)) if held * (1 if side == BUY else -1) < 0 else Decimal(0)
        if not qty:
            self.done[cid] = {**o, "status": "EXPIRED"}
            return
        rules = await self.rules(symbol)
        if forced_price is None:
            filled, avg, best = self._quote(symbol, side, qty, None)
        else:
            slip = self.s.paper_pessimistic_slippage_bps / 10_000
            avg = forced_price * (1 + (slip if side == BUY else -slip))
            filled, best = qty, forced_price
        await self._apply(symbol, side, filled, avg, cid, rules.taker, best)
        self.done[cid] = {**o, "status": "FILLED", "filled": str(filled), "avg": str(avg)}

    async def _liquidate(self, symbol: str, p: dict) -> None:
        held = D(p["qty"])
        side = SELL if held > 0 else BUY
        rules = await self.rules(symbol)
        price = D(p["liq"])
        margin = D(p["margin"])
        wallet_before = self.wallet
        await self._apply(symbol, side, abs(held), price, None, rules.taker, price, adverse=False)
        self.wallet = min(self.wallet, wallet_before - margin)  # the isolated margin is lost
        for cid, o in list(self.orders.items()):
            if o["symbol"] == symbol:
                self.done[cid] = {**self.orders.pop(cid), "status": "EXPIRED"}
        log.warning("PAPER liquidation %s at %s", symbol, fmt(price))

    async def on_trade(self, symbol: str, price: Decimal, qty: Decimal) -> None:
        changed = False
        async with self._lock:
            for cid, o in list(self.orders.items()):
                if o["symbol"] != symbol or o["algo"]:
                    continue
                limit, side = D(o["price"]), o["side"]
                through = price < limit if side == BUY else price > limit
                ahead = D(o["ahead"])
                if price == limit:
                    o["ahead"] = str(max(Decimal(0), ahead - qty))
                    continue
                if not through:
                    continue
                used = min(ahead, qty)
                o["ahead"] = str(ahead - used)
                take = min(qty - used, D(o["qty"]) - D(o["filled"]))
                if take <= 0:
                    continue
                rules = await self.rules(symbol)
                await self._apply(symbol, side, take, limit, cid, rules.maker, limit, adverse=False)
                filled = D(o["filled"]) + take
                o.update(filled=str(filled), avg=str(limit), margin=str(
                    D(o.get("margin", "0")) * (1 - take / D(o["qty"]))),
                         status="FILLED" if filled >= D(o["qty"]) else "PARTIALLY_FILLED")
                if o["status"] == "FILLED":
                    self.done[cid] = self.orders.pop(cid)
                changed = True
            if changed:
                await self._save()
        if changed:
            await self._changed(symbol)

    async def _fund(self, symbol: str) -> bool:
        p = self.pos.get(symbol)
        info = self.market.funding.get(symbol)
        if not p:
            return False
        now = self.clock()
        if now < p["next_funding"]:
            if info:
                p["rate"] = str(info.get("rate", p["rate"]))
                p["next_funding"] = info.get("next_time") or p["next_funding"]
            return False
        mark = self.market.mark(symbol) or D(p["entry"])
        paid = D(p["qty"]) * mark * D(p["rate"])  # longs pay a positive rate
        self.wallet -= paid
        ts = p["next_funding"]
        await self.store.put("paper_funding", f"{symbol}:{ts}", {"symbol": symbol, "paid": paid, "ts": ts,
                                                                 "rate": p["rate"]}, ts=now)
        following = (info or {}).get("next_time", 0)
        p["next_funding"] = following if following > now else ts + EIGHT_HOURS
        return True

    async def catch_up(self) -> None:
        """After downtime, assume any trigger touched by 1m candles in the gap was hit (pessimistic)."""
        if not self.client or not self.pos or not self.seen_ms or self.clock() - self.seen_ms < 90_000:
            return
        for symbol in list(self.pos):
            try:
                rows = await self.client.klines(symbol, "1m", limit=1500, start=self.seen_ms)
            except Exception as exc:
                log.warning("paper catch-up for %s failed: %s", symbol, exc)
                continue
            async with self._lock:
                for cid, o in sorted(self.orders.items(), key=lambda kv: kv[1]["type"] != STOP_MARKET):
                    if o["symbol"] != symbol or not o["algo"] or cid not in self.orders:
                        continue
                    trigger = D(o["price"])
                    falling = (o["side"] == SELL) == (o["type"] == STOP_MARKET)
                    for row in rows:
                        high, low, opened = D(row[2]), D(row[3]), D(row[1])
                        if (low <= trigger) if falling else (high >= trigger):
                            gap = min(opened, trigger) if falling else max(opened, trigger)
                            await self._fire(cid, o, forced_price=gap)
                            break
                await self._save()
