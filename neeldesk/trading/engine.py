"""One engine per book: the plan state machine and position protection (the fast loop).

    ARMED -> ENTERING -> OPEN -> CLOSED -> REVIEWED        REJECTED / EXPIRED / INVALIDATED
    protection: UNPROTECTED -> PROTECTION_PENDING -> PROTECTED -> EXITING

Every mutation holds one lock per book, so order submission is serialised. Nothing here waits for an
AI call. Entries are immediate (IOC or MARKET) orders sent when code sees the trigger, so nothing
can fill while the app is down and be left without a stop.
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

from ..config import Settings
from ..domain import (ARMED, CLOSED, ENTERING, EXPIRED, INVALIDATED, LONG, NONE, OPEN, PROTECTED,
                      PROTECTION_PENDING, REJECTED, EXITING, TRANSITIONS, UNPROTECTED, TradePlan)
from ..market import indicators as ind
from ..market.data import MarketData
from ..util import D, floor_step, iso, new_id, now_ms, parse_iso, round_tick
from .base import (BUY, OPEN_STATUSES, STOP_MARKET, TAKE_PROFIT_MARKET, Executor, OrderRejected,
                   client_id, owner_of)
from .trade import Trade
from .validate import (Rejection, check_entry_market, check_percent_price, check_plan_shape,
                       check_symbol, entry_limit, liquidation_price, size_order, split_targets)

log = logging.getLogger(__name__)
SOFT = {"OUTSIDE_ZONE", "SPREAD", "STALE_DATA"}


class BookEngine:
    def __init__(self, book: str, executor: Executor, market: MarketData, store, settings: Settings,
                 instance_id: str, *, gate=None, notify=None, on_closed=None, on_state=None, clock=now_ms):
        self.book, self.ex, self.market, self.store, self.s = book, executor, market, store, settings
        self.instance_id, self.clock = instance_id, clock
        self.gate = gate or (lambda: (True, ""))
        self.notify, self.on_closed, self.on_state = notify, on_closed, on_state
        self.trades: dict[str, Trade] = {}
        self.foreign: set[str] = set()
        self.foreign_instance = False
        self.reservations: dict[str, Decimal] = {}
        self.lock = asyncio.Lock()
        self._complaints: dict[str, str] = {}

    # ---- persistence and logging -----------------------------------------------------------------
    async def load(self) -> None:
        for doc in await self.store.find("trades", {"book": self.book, "active": True}):
            trade = Trade.from_doc(doc)
            self.trades[trade.id] = trade
        for doc in await self.store.find("reservations", {"book": self.book, "released": False}):
            trade = self.trades.get(doc["trade_id"])
            if trade and trade.pending_entry:
                self.reservations[doc["id"]] = D(doc["amount"])
            else:
                await self.store.put("reservations", doc["id"], {**doc, "released": True})

    async def save(self, t: Trade) -> None:
        await self.store.put("trades", t.id, t.to_doc(), ts=t.created_ms)

    async def event(self, level: str, kind: str, message: str, t: Trade | None = None,
                    symbol: str = "", data: dict | None = None) -> None:
        symbol = symbol or (t.symbol if t else "")
        getattr(log, "critical" if level == "CRITICAL" else level.lower(), log.info)(
            "[%s] %s %s: %s", self.book, symbol, kind, message)
        doc = {"ts": self.clock(), "level": level, "kind": kind, "book": self.book, "symbol": symbol,
               "trade_id": t.id if t else "", "message": message, "data": data or {}}
        await self.store.put("events", new_id("e"), doc, ts=doc["ts"])
        if self.notify and level in ("WARNING", "CRITICAL", "TRADE"):
            await self.notify(level, f"[{self.book}] {symbol} {message}".strip())

    async def move(self, t: Trade, state: str, reason: str = "") -> None:
        if state == t.state:
            return
        if state not in TRANSITIONS.get(t.state, set()):
            raise RuntimeError(f"illegal transition {t.state} -> {state} for {t.id}")
        previous, t.state = t.state, state
        if reason:
            t.reason = reason
        if state in (REJECTED, EXPIRED, INVALIDATED, CLOSED):
            t.closed_ms, t.protection = self.clock(), NONE
        await self.save(t)
        level = "WARNING" if state == REJECTED else "INFO"
        await self.event(level, "STATE", f"{previous} -> {state}" + (f" ({reason})" if reason else ""), t)
        if not t.active:
            self.trades.pop(t.id, None)
        if self.on_state:
            await self.on_state(t)

    def active(self, symbol: str) -> Trade | None:
        return next((t for t in self.trades.values() if t.symbol == symbol), None)

    def open_trades(self) -> list[Trade]:
        return [t for t in self.trades.values() if t.state == OPEN]

    def _cid(self, t: Trade, kind: str) -> str:
        t.seq += 1
        return client_id(self.instance_id, t.id, kind, t.seq)

    # ---- margin reservation ----------------------------------------------------------------------
    def available(self, exchange_available: Decimal) -> Decimal:
        pending = sum(self.reservations.values(), Decimal(0))
        return exchange_available - pending - exchange_available * self.s.margin_buffer_pct / 100

    async def reserve(self, t: Trade, amount: Decimal) -> str:
        rid = new_id("r")
        await self.store.put("reservations", rid, {"id": rid, "book": self.book, "trade_id": t.id,
                                                   "amount": amount, "released": False})
        self.reservations[rid] = amount
        t.reservation_id = rid
        return rid

    async def release(self, t: Trade) -> None:
        rid = t.reservation_id
        if rid and self.reservations.pop(rid, None) is not None:
            await self.store.put("reservations", rid, {"id": rid, "book": self.book, "trade_id": t.id,
                                                       "amount": "0", "released": True})

    # ---- arming ----------------------------------------------------------------------------------
    async def arm(self, plan: TradePlan, started_ms: int | None = None) -> Trade:
        """Accept a plan into this book. Returns the trade, which may already be REJECTED."""
        async with self.lock:
            trade_id = f"{self.book}:{plan.plan_id}"
            known = await self.store.get("trades", trade_id)
            if known:
                return self.trades.get(trade_id) or Trade.from_doc(known)
            t = Trade(trade_id, plan.plan_id, plan.decision_id, self.book, plan.symbol, plan.direction,
                      plan.setup, plan.model_dump(), created_ms=self.clock())
            try:
                if plan.symbol in self.foreign:
                    raise Rejection("FOREIGN", "symbol has a position or order NEELDESK did not create")
                current = self.active(plan.symbol)
                if current and current.state != ARMED:
                    raise Rejection("SYMBOL_BUSY", "a position is already open or entering on this symbol")
                check_plan_shape(plan)
                check_symbol(plan.symbol, self.market, self.s)
                if parse_iso(plan.valid_until) <= self.clock():
                    raise Rejection("EXPIRED", "valid_until is in the past")
            except (Rejection, ValueError) as exc:
                t.state, t.reason, t.closed_ms = REJECTED, str(exc), self.clock()
                await self.save(t)
                await self.event("WARNING", "REJECTED", str(exc), t)
                if self.on_state:
                    await self.on_state(t)
                return t
            if current:  # replace the unfilled plan; it has no resting order to cancel
                await self.move(current, INVALIDATED, "replaced by a newer plan")
            self.trades[t.id] = t
            await self.save(t)
            await self.event("INFO", "ARMED", f"{plan.direction} {plan.trigger.type} {plan.trigger.price} "
                             f"margin {plan.margin_pct}% x{plan.leverage}", t)
            if self.on_state:
                await self.on_state(t)
            if self._already_fired(plan, started_ms or t.created_ms):
                await self._enter(t, late=plan.trigger.type != "MARKET")
            return t

    def _already_fired(self, plan: TradePlan, since_ms: int) -> bool:
        kind, level = plan.trigger.type, D(plan.trigger.price)
        if kind == "MARKET":
            return True
        if kind.startswith("CLOSE"):
            series = self.market.closed(plan.symbol, plan.trigger.timeframe)
            recent = [c for c in series if c.close_time >= since_ms]
            return any(D(c.close) > level if kind == "CLOSE_ABOVE" else D(c.close) < level for c in recent)
        return self._touched(plan, self.market.last(plan.symbol))

    @staticmethod
    def _touched(plan: TradePlan, price: Decimal | None) -> bool:
        if price is None:
            return False
        level, long = D(plan.trigger.price), plan.direction == LONG
        if plan.trigger.type == "LIMIT_TOUCH":
            return price <= level if long else price >= level
        if plan.trigger.type == "STOP_ENTRY":
            return price >= level if long else price <= level
        return False

    # ---- entry -----------------------------------------------------------------------------------
    async def _blocked(self, t: Trade, code: str, why: str, late: bool) -> None:
        if late:
            await self.move(t, EXPIRED, f"late plan failed re-validation: {why}")
        elif code in SOFT | {"GATE", "UNPROTECTED"} and t.plan["trigger"]["type"] != "MARKET":
            if self._complaints.get(t.id) != code:  # log once, keep waiting until expiry
                self._complaints[t.id] = code
                await self.event("INFO", "WAITING", why, t)
        else:
            await self.move(t, REJECTED, why)

    async def _enter(self, t: Trade, late: bool = False) -> None:
        if t.state != ARMED:
            return
        ok, why = self.gate()
        if not ok:
            return await self._blocked(t, "GATE", why, late)
        if any(o.protection != PROTECTED for o in self.open_trades()):
            return await self._blocked(t, "UNPROTECTED", "another position is not protected", late)
        plan = t.trade_plan
        try:
            if t.symbol in self.foreign:
                raise Rejection("FOREIGN", "symbol has a position or order NEELDESK did not create")
            info = check_symbol(t.symbol, self.market, self.s)
            check_entry_market(plan, self.market, self.s)
            account = await self.ex.account()
            rules = await self.ex.rules(t.symbol)
            limit = entry_limit(plan, info)
            check_percent_price(limit, self.market.mark(t.symbol), info, t.entry_side)
            sizing = size_order(plan, info, rules, equity=account.equity,
                                available=self.available(account.available), entry_ref=limit)
            # The venue holds an open position on this symbol that we have no record of.
            if t.symbol in await self.ex.positions():
                self.foreign.add(t.symbol)
                raise Rejection("FOREIGN", "venue already holds a position on this symbol")
        except Rejection as exc:
            return await self._blocked(t, exc.code, str(exc), late)
        except Exception as exc:  # fail closed: unknown account or rules means no entry
            log.exception("entry pre-checks failed")
            return await self._blocked(t, "STALE_DATA", f"pre-checks failed: {type(exc).__name__}", late)
        cid = self._cid(t, "E")
        await self.reserve(t, sizing.margin + sizing.fee)
        t.entry_cids.append(cid)
        t.pending_entry = cid
        t.stop_price = str(sizing.stop)
        t.planned_tps = [[str(p), str(q)] for p, q in sizing.targets]
        t.margin, t.leverage = str(sizing.margin), sizing.leverage
        t.note = f"loss at stop {sizing.loss_at_stop:.4f} USDT, liquidation {sizing.liq_price:.6f}" + (
            " (fee/bracket values assumed)" if rules.assumed else "")
        await self.move(t, ENTERING)  # persisted before anything is sent
        try:
            await self.ex.prepare(t.symbol, sizing.leverage)
        except Exception as exc:
            await self.release(t)
            t.pending_entry = ""
            return await self.move(t, REJECTED, f"could not set isolated margin/leverage: {exc}")
        try:
            await self.ex.order(t.symbol, t.entry_side, sizing.qty, cid, limit=limit)
        except OrderRejected as exc:
            await self.release(t)
            t.pending_entry = ""
            return await self.move(t, REJECTED, f"exchange rejected the entry: {exc}")
        except Exception as exc:
            await self.event("WARNING", "UNKNOWN_ORDER", f"entry state unknown, querying: {exc}", t)
        await self._resolve_entry(t)

    async def _resolve_entry(self, t: Trade) -> None:
        """Query first: never assume what happened to an order."""
        cid = t.pending_entry
        if not cid:
            return
        try:
            result = await self.ex.get_order(t.symbol, cid)
        except Exception as exc:
            await self.event("WARNING", "UNKNOWN_ORDER", f"cannot query entry: {exc}", t)
            return
        if result is None:
            t.missing += 1
            if t.missing < 3:
                return await self.save(t)
        elif result.status in OPEN_STATUSES:
            return
        elif result.filled_qty > 0:
            t.order_filled[cid] = [str(result.filled_qty), str(result.avg_price)]
        t.pending_entry, t.missing = "", 0
        if t.order_filled and not t.opened_ms:
            t.opened_ms = self.clock()
        await self._sync(t)
        await self.release(t)
        if t.qty <= 0:
            if t.state == ENTERING:
                if t.fills:  # filled and already gone
                    await self.move(t, OPEN)
                    return await self._finalize(t)
                if t.plan["trigger"]["type"] in ("LIMIT_TOUCH", "STOP_ENTRY") and result is not None:
                    return await self.move(t, ARMED, "no fill inside the entry zone")
                return await self.move(t, REJECTED, "no fill inside the entry zone")
            return
        if t.state == ENTERING:
            t.protection = UNPROTECTED
            t.opened_ms = t.opened_ms or self.clock()
            t.best = t.entry_avg
            t.initial_risk = str(abs(D(t.entry_avg) - D(t.stop_price)) * D(t.entry_qty))
            await self.move(t, OPEN)
            await self.event("TRADE", "FILLED", f"{t.direction} {t.entry_qty} @ {D(t.entry_avg):.8g}", t)
        await self._protect(t)

    # ---- fills -----------------------------------------------------------------------------------
    async def _sync(self, t: Trade) -> None:
        fills = await self.ex.fills(t.symbol, t.created_ms - 5_000)
        known = {f["id"] for f in t.fills}
        for f in fills:
            if f.fill_id in known:
                continue
            if f.side == t.entry_side:
                if f.client_id not in t.entry_cids:
                    continue  # not an order of ours: never adopt it
                t.opened_ms = t.opened_ms or f.ts
            elif not (t.opened_ms and f.ts >= t.opened_ms - 1_000):
                continue
            t.fills.append({"id": f.fill_id, "cid": f.client_id or "", "side": f.side, "qty": str(f.qty),
                            "price": str(f.price), "fee": str(f.fee), "ts": f.ts,
                            "opt": str(f.price_opt or f.price), "pess": str(f.price_pess or f.price)})
        if t.opened_ms:
            try:
                t.funding = str(await self.ex.funding_paid(t.symbol, t.opened_ms))
            except Exception as exc:
                log.warning("funding for %s unavailable: %s", t.symbol, exc)
        t.recompute()
        filled_tps = {f["cid"] for f in t.fills}
        for tp in t.tps:
            if tp["cid"] in filled_tps:
                tp["status"] = "FILLED"
        await self.save(t)

    # ---- protection ------------------------------------------------------------------------------
    async def _place_stop(self, t: Trade, price: Decimal, qty: Decimal) -> None:
        """One attempt. The same clientAlgoId is reused for the same price and size, so no duplicates."""
        key = f"{price}/{qty}"
        if not t.pending_stop or t.pending_stop_key != key:
            t.pending_stop, t.pending_stop_key = self._cid(t, "S"), key
            await self.save(t)
        cid = t.pending_stop
        existing = await self.ex.get_order(t.symbol, cid, True)
        if existing and existing.status != "NEW":
            t.pending_stop = ""
            raise OrderRejected(f"stop {cid} is {existing.status}")
        if not existing:
            await self.ex.place_trigger(t.symbol, t.exit_side, qty, price, cid, STOP_MARKET)
        old = t.stop_cid
        t.stop_cid, t.stop_qty, t.stop_price, t.pending_stop = cid, str(qty), str(price), ""
        await self.save(t)
        if old and old != cid:  # new stop is live before the old one goes
            await self._cancel(t, old, True)

    async def _cancel(self, t: Trade, cid: str, algo: bool) -> None:
        try:
            await self.ex.cancel(t.symbol, cid, algo)
        except Exception as exc:
            await self.event("WARNING", "CANCEL_FAILED", f"{cid}: {exc}", t)

    async def _stop_is_live(self, t: Trade) -> bool:
        if not t.stop_cid:
            return False
        order = await self.ex.get_order(t.symbol, t.stop_cid, True)
        return bool(order and order.status == "NEW")

    async def _protect(self, t: Trade, may_close: bool = True) -> None:
        if t.state != OPEN or t.qty <= 0 or (t.protection == EXITING and may_close):
            return
        qty = t.qty
        try:
            if D(t.stop_qty) == qty and await self._stop_is_live(t):
                if t.protection != PROTECTED:
                    t.protection = PROTECTED
                    await self.save(t)
                return await self._ensure_targets(t)
        except Exception as exc:
            await self.event("WARNING", "PROTECTION", f"cannot verify stop: {exc}", t)
            return
        t.protection = PROTECTION_PENDING
        await self.save(t)
        last: Exception | None = None
        for attempt in range(self.s.stop_place_retries):
            try:
                await self._place_stop(t, D(t.stop_price), qty)
                t.protection = PROTECTED
                await self.save(t)
                await self.event("INFO", "PROTECTED", f"stop {t.stop_price} for {qty}", t)
                return await self._ensure_targets(t)
            except OrderRejected as exc:
                last = exc
                if exc.would_trigger:
                    break
            except Exception as exc:
                last = exc
            await asyncio.sleep(self.s.retry_delay_s * (attempt + 1))
        try:
            covered = D(t.stop_qty) >= qty and await self._stop_is_live(t)
        except Exception:
            covered = False
        if covered:  # the older, larger reduce-only stop still covers the whole position
            t.protection = PROTECTED
            await self.save(t)
            return await self.event("WARNING", "PROTECTION", f"stop resize failed, old stop kept: {last}", t)
        t.protection = UNPROTECTED
        await self.save(t)
        await self.event("CRITICAL", "UNPROTECTED", f"stop could not be placed ({last})", t)
        if may_close:
            await self._close(t, "stop could not be placed; closed")

    async def _ensure_targets(self, t: Trade) -> None:
        if t.tps or not t.planned_tps:
            return
        t.tps = [{"price": p, "qty": q, "cid": self._cid(t, "T"), "status": "PENDING"} for p, q in t.planned_tps]
        t.planned_tps = []
        await self.save(t)
        for tp in t.tps:
            try:
                await self.ex.place_trigger(t.symbol, t.exit_side, D(tp["qty"]), D(tp["price"]), tp["cid"],
                                            TAKE_PROFIT_MARKET)
                tp["status"] = "NEW"
            except Exception as exc:
                tp["status"] = "CODE"  # watched by code instead; the stop still protects the position
                await self.event("WARNING", "TARGET", f"target {tp['price']} watched by code: {exc}", t)
        await self.save(t)

    # ---- exits -----------------------------------------------------------------------------------
    async def _close(self, t: Trade, reason: str, qty: Decimal | None = None) -> None:
        if t.state != OPEN:
            return
        full = qty is None or qty >= t.qty
        if full:
            t.protection, t.reason = EXITING, reason
            await self.save(t)
        for attempt in range(self.s.stop_place_retries if full else 1):
            await self._sync(t)
            if t.qty <= 0:
                break
            cid = self._cid(t, "X")
            await self.save(t)
            try:
                await self.ex.order(t.symbol, t.exit_side, t.qty if full else qty, cid, reduce_only=True)
            except Exception as exc:
                await self.event("WARNING", "EXIT", f"reduce-only close failed: {exc}", t)
            await self._sync(t)
            if not full or t.qty <= 0:
                break
            await asyncio.sleep(self.s.retry_delay_s * (attempt + 1))
        if t.qty <= 0:
            return await self._finalize(t)
        if full:
            t.protection = UNPROTECTED
            await self.save(t)
            await self.event("CRITICAL", "CLOSE_FAILED", f"{t.qty} still open after close attempts", t)
        await self._protect(t, may_close=False)

    async def _finalize(self, t: Trade) -> None:
        for cid in [t.stop_cid, t.pending_stop] + [tp["cid"] for tp in t.tps if tp["status"] == "NEW"]:
            if cid:
                await self._cancel(t, cid, True)
        exits = [f["cid"] for f in t.fills if f["side"] == t.exit_side]
        if not t.reason and exits:
            last = exits[-1]
            t.reason = ("stop" if last == t.stop_cid else
                        "take profit" if any(tp["cid"] == last for tp in t.tps) else "closed at the venue")
        await self._sync(t)
        risk = D(t.initial_risk)
        t.r = float(D(t.net) / risk) if risk else 0.0
        await self.move(t, CLOSED, t.reason or "closed")
        await self.event("TRADE", "CLOSED", f"{t.reason}: net {D(t.net):.4f} USDT ({t.r:+.2f}R)", t)
        if self.on_closed:
            result = self.on_closed(t)
            if asyncio.iscoroutine(result):
                await result

    async def close(self, trade_id: str, reason: str) -> None:
        async with self.lock:
            t = self.trades.get(trade_id)
            if not t:
                return
            if t.state == ARMED:
                await self.move(t, INVALIDATED, reason)
            elif t.state == ENTERING:
                await self._resolve_entry(t)
                if t.state == OPEN:
                    await self._close(t, reason)
            else:
                await self._close(t, reason)

    async def withdraw(self, plan_id: str, reason: str) -> None:
        async with self.lock:
            t = self.trades.get(f"{self.book}:{plan_id}")
            if t and t.state == ARMED:
                await self.move(t, INVALIDATED, reason)

    # ---- fast loop -------------------------------------------------------------------------------
    async def on_price(self, symbol: str) -> None:
        t = self.active(symbol)
        if not t:
            return
        async with self.lock:
            price = self.market.last(symbol)
            if price is None:
                return
            if t.state == ARMED:
                for rule in t.plan["invalidation"]:
                    level = D(rule["price"])
                    if (rule["type"] == "PRICE_ABOVE" and price > level) or (
                            rule["type"] == "PRICE_BELOW" and price < level):
                        return await self.move(t, INVALIDATED, f"{rule['type']} {level}")
                if self._touched(t.trade_plan, price):
                    await self._enter(t)
            elif t.state == OPEN:
                for tp in t.tps:
                    if tp["status"] == "CODE" and (price - D(tp["price"])) * t.sign >= 0:
                        tp["status"] = "SENT"
                        await self._close(t, "", D(tp["qty"]))
                        await self._protect(t)

    async def on_candle(self, symbol: str, tf: str, candle) -> None:
        t = self.active(symbol)
        if not t:
            return
        async with self.lock:
            plan = t.trade_plan
            close = D(candle.close)
            if t.state == ARMED and candle.close_time > t.created_ms:
                for rule in t.plan["invalidation"]:
                    level = D(rule["price"])
                    if rule["timeframe"] == tf and (
                            (rule["type"] == "CLOSE_ABOVE" and close > level)
                            or (rule["type"] == "CLOSE_BELOW" and close < level)):
                        return await self.move(t, INVALIDATED, f"{tf} {rule['type']} {level}")
                kind, level = plan.trigger.type, D(plan.trigger.price)
                if tf == plan.trigger.timeframe and (
                        (kind == "CLOSE_ABOVE" and close > level) or (kind == "CLOSE_BELOW" and close < level)):
                    await self._enter(t)
            elif (t.state == OPEN and tf == plan.trigger.timeframe and candle.close_time > t.opened_ms
                  and candle.close_time > t.last_bar_ms):
                t.bars, t.last_bar_ms = t.bars + 1, candle.close_time
                t.best = str(max(D(t.best), close) if t.sign > 0 else min(D(t.best), close))
                await self.save(t)
                if plan.time_stop_bars and t.bars >= plan.time_stop_bars:
                    return await self._close(t, "time stop")
                await self._trail(t, plan, tf)

    async def _trail(self, t: Trade, plan: TradePlan, tf: str) -> None:
        if plan.trail.mode == "NONE" or t.planned_tps or any(tp["status"] != "FILLED" for tp in t.tps):
            return  # trailing applies to what is left after the targets
        series = self.market.closed(t.symbol, tf)
        info = self.market.symbols[t.symbol]
        if plan.trail.mode == "ATR":
            atr = ind.atr(series)[-1] if len(series) > 15 else None
            if atr is None:
                return
            level = D(t.best) - t.sign * D(plan.trail.atr_mult) * D(atr)
        else:
            window = series[-20:]
            level = D(min(c.low for c in window) if t.sign > 0 else max(c.high for c in window))
        level = round_tick(level, info.tick)
        mark = self.market.mark(t.symbol)
        if (level - D(t.stop_price)) * t.sign <= 0 or mark is None or (mark - level) * t.sign <= 0:
            return  # the stop only tightens
        try:
            await self._place_stop(t, level, t.qty)
            await self.event("INFO", "TRAIL", f"stop moved to {level}", t)
        except Exception as exc:
            await self.event("WARNING", "TRAIL", f"stop not moved, old stop kept: {exc}", t)

    async def on_venue_event(self, symbol: str) -> None:
        t = self.active(symbol)
        if not t:
            return
        async with self.lock:
            await self._advance(t, await self._positions_or_none())

    async def _positions_or_none(self):
        try:
            return await self.ex.positions()
        except Exception as exc:
            log.warning("[%s] positions unavailable: %s", self.book, exc)
            return None

    async def _advance(self, t: Trade, positions) -> None:
        try:
            if t.state == ENTERING:
                await self._resolve_entry(t)
            elif t.state == OPEN:
                if t.pending_entry:
                    await self._resolve_entry(t)
                await self._sync(t)
                if t.qty <= 0:
                    return await self._finalize(t)
                if positions is not None:
                    held = positions.get(t.symbol)
                    if held is None or (held.qty > 0) != (t.sign > 0):
                        t.missing += 1
                        if t.missing >= 3:
                            t.reason = "position no longer exists at the venue"
                            await self.event("CRITICAL", "MISSING", t.reason, t)
                            return await self._finalize(t)
                        return await self.save(t)
                    t.missing = 0
                if t.protection == EXITING:
                    return await self._close(t, t.reason)
                await self._protect(t)
        except Exception as exc:
            log.exception("advance failed for %s", t.id)
            await self.event("WARNING", "ENGINE", f"{type(exc).__name__}: {exc}", t)

    async def tick(self) -> None:
        async with self.lock:
            if not self.trades:
                return
            positions = await self._positions_or_none() if self.open_trades() else None
            for t in list(self.trades.values()):
                if t.state == ARMED:
                    if parse_iso(t.plan["valid_until"]) <= self.clock():
                        await self.move(t, EXPIRED, f"valid_until {iso(parse_iso(t.plan['valid_until']))}")
                    elif self._touched(t.trade_plan, self.market.last(t.symbol)):
                        await self._enter(t)
                else:
                    await self._advance(t, positions)

    # ---- position manager actions ----------------------------------------------------------------
    async def manage(self, trade_id: str, action: str, *, stop: float | None = None,
                     margin_pct: float | None = None, close_pct: float | None = None,
                     targets: list | None = None, reason: str = "") -> str:
        async with self.lock:
            t = self.trades.get(trade_id)
            if not t or t.state != OPEN:
                return "REJECTED: no open position"
            try:
                result = await self._manage(t, action, stop, margin_pct, close_pct, targets, reason)
            except Rejection as exc:
                result = f"REJECTED: {exc}"
            except Exception as exc:
                log.exception("manage failed")
                result = f"FAILED: {type(exc).__name__}: {exc}"
            await self.event("INFO" if result == "OK" else "WARNING", "MANAGE",
                             f"{action} ({reason}): {result}", t)
            return result

    async def _manage(self, t, action, stop, margin_pct, close_pct, targets, reason) -> str:
        if action == "HOLD":
            return "OK"
        if action == "CLOSE":
            await self._close(t, f"position manager: {reason}")
            return "OK"
        if t.protection != PROTECTED:
            raise Rejection("UNPROTECTED", "position is not protected")
        info = self.market.symbols[t.symbol]
        mark = self.market.mark(t.symbol)
        if mark is None or self.market.age_s(t.symbol) > self.s.data_max_age_s:
            raise Rejection("STALE_DATA", "market data is stale")
        if action == "TIGHTEN_STOP":
            level = round_tick(D(stop or 0), info.tick)
            if (level - D(t.stop_price)) * t.sign <= 0:
                raise Rejection("WIDENS_STOP", "a stop may only move in the protective direction")
            if (mark - level) * t.sign <= 0:
                raise Rejection("WRONG_SIDE_STOP", "stop would trigger immediately")
            await self._place_stop(t, level, t.qty)
            return "OK"
        if action == "REDUCE":
            qty = floor_step(t.qty * D(close_pct or 0) / 100, info.qty_step())
            if qty <= 0 or qty < info.min_qty or (t.qty - qty > 0 and t.qty - qty < info.min_qty):
                raise Rejection("BELOW_MINIMUM", "reduction or remainder is below the minimum quantity")
            await self._close(t, "", None if qty >= t.qty else qty)
            await self._protect(t)
            return "OK"
        if action == "CHANGE_TARGETS":
            pairs = []
            for tp in targets or []:
                price, pct = D(tp["price"]), D(tp["close_pct"])
                if (price - mark) * t.sign <= 0 or pct <= 0:
                    raise Rejection("WRONG_SIDE_TARGET", f"target {price} is not on the profit side")
                pairs.append((price, pct))
            if sum(p for _, p in pairs) > Decimal("100.000001"):
                raise Rejection("TARGETS_OVER_100", "percentages add to more than 100")
            pairs.sort(key=lambda p: t.sign * p[0])
            for tp in t.tps:
                if tp["status"] == "NEW":
                    await self._cancel(t, tp["cid"], True)
            t.tps = []
            t.planned_tps = [[str(p), str(q)] for p, q in split_targets(t.qty, pairs, info, mark)]
            await self._ensure_targets(t)
            await self.save(t)
            return "OK"
        if action == "ADD":
            return await self._add(t, info, mark, margin_pct or 0)
        raise Rejection("UNKNOWN_ACTION", action)

    async def _add(self, t, info, mark, margin_pct: float) -> str:
        ok, why = self.gate()
        if not ok:
            raise Rejection("GATE", why)
        if any(o.protection != PROTECTED for o in self.open_trades()):
            raise Rejection("UNPROTECTED", "another position is not protected")
        if self.s.pm_reject_averaging_down and (mark - D(t.entry_avg)) * t.sign <= 0:
            raise Rejection("AVERAGING_DOWN", "adding to a losing position is not allowed")
        book = self.market.books[t.symbol]
        if book.spread_bps is None or book.spread_bps > self.s.exec_max_spread_bps:
            raise Rejection("SPREAD", "spread too wide")
        touch = book.best_ask if t.sign > 0 else book.best_bid
        band = touch * self.s.exec_max_spread_bps / 10_000
        limit = round_tick(touch + t.sign * band, info.tick)
        check_percent_price(limit, mark, info, t.entry_side)
        account = await self.ex.account()
        rules = await self.ex.rules(t.symbol)
        plan = t.trade_plan.model_copy(update={"margin_pct": margin_pct, "leverage": t.leverage,
                                               "stop_loss": float(t.stop_price), "take_profits": []})
        qty = floor_step(account.equity * D(margin_pct) / 100 * t.leverage / limit, info.qty_step())
        if qty < info.min_valid_qty(limit):
            raise Rejection("BELOW_MINIMUM", "add is below the minimum order size")
        notional = (t.qty + qty) * limit
        bracket = rules.bracket(notional)
        if bracket is None or t.leverage > bracket.max_leverage:
            raise Rejection("LEVERAGE_BRACKET", "leverage exceeds the bracket maximum at the new size")
        cost = qty * limit / t.leverage + qty * limit * rules.taker
        if cost > self.available(account.available):
            raise Rejection("INSUFFICIENT_MARGIN", f"needs {cost:.4f} USDT")
        average = (D(t.entry_avg) * t.qty + limit * qty) / (t.qty + qty)
        liq = liquidation_price(plan.direction, average, t.qty + qty, D(t.margin) + qty * limit / t.leverage,
                                bracket.mmr, bracket.cum)
        stop = D(t.stop_price)
        if (stop - liq) * t.sign <= 0 and liq > 0:
            raise Rejection("STOP_BEYOND_LIQUIDATION", "stop would be beyond liquidation at the new size")
        cid = self._cid(t, "E")
        await self.reserve(t, cost)
        t.entry_cids.append(cid)
        t.pending_entry = cid
        await self.save(t)
        try:
            await self.ex.order(t.symbol, t.entry_side, qty, cid, limit=limit)
        except OrderRejected as exc:
            t.pending_entry = ""
            await self.release(t)
            raise Rejection("EXCHANGE", str(exc)) from None
        except Exception as exc:
            await self.event("WARNING", "UNKNOWN_ORDER", f"add state unknown, querying: {exc}", t)
        before = t.qty
        await self._resolve_entry(t)
        if t.qty > before:
            t.margin = str(D(t.margin) + (t.qty - before) * D(t.entry_avg) / t.leverage)
            t.initial_risk = str(max(D(t.initial_risk), abs(D(t.entry_avg) - D(t.stop_price)) * t.qty))
            await self.save(t)
            return "OK"
        raise Rejection("NO_FILL", "add order did not fill")

    # ---- reconciliation --------------------------------------------------------------------------
    async def reconcile(self) -> dict:
        """Exchange is the source of truth. Classify every order and position: ours, orphaned or FOREIGN."""
        async with self.lock:
            positions = await self.ex.positions()
            for t in list(self.trades.values()):
                if t.state in (ENTERING, OPEN):
                    await self._advance(t, positions)
            referenced = set()
            for t in self.trades.values():
                referenced |= {t.stop_cid, t.pending_stop, t.pending_entry} | {tp["cid"] for tp in t.tps}
            foreign, orphans, other_instance = set(), [], False
            for order in await self.ex.open_orders():
                owner = owner_of(order.client_id)
                if owner is None:
                    foreign.add(order.symbol)
                elif owner != self.instance_id:
                    foreign.add(order.symbol)
                    other_instance = True
                elif order.client_id not in referenced:
                    orphans.append(order)
            for order in orphans:
                await self.ex.cancel(order.symbol, order.client_id, order.algo)
                await self.event("WARNING", "ORPHAN", f"cancelled orphaned order {order.client_id}",
                                 symbol=order.symbol)
            ours = {t.symbol for t in self.trades.values() if t.state in (ENTERING, OPEN)}
            positions = await self.ex.positions()
            foreign |= {s for s in positions if s not in ours}
            for symbol in foreign - self.foreign:
                await self.event("WARNING", "FOREIGN", "position or order not created here: skipping symbol",
                                 symbol=symbol)
            if other_instance and not self.foreign_instance:
                await self.event("CRITICAL", "FOREIGN_INSTANCE",
                                 "another NEELDESK installation is trading this account: new entries blocked")
            self.foreign, self.foreign_instance = foreign, self.foreign_instance or other_instance
            return {"foreign": sorted(foreign), "orphans": len(orphans), "other_instance": other_instance}

    async def saw_client_id(self, cid: str) -> None:
        """Fills and order updates from another installation also block new entries."""
        owner = owner_of(cid)
        if owner and owner != self.instance_id and not self.foreign_instance:
            self.foreign_instance = True
            await self.event("CRITICAL", "FOREIGN_INSTANCE",
                             "activity from another NEELDESK installation: new entries blocked")

    def all_protected(self) -> bool:
        return all(t.protection == PROTECTED for t in self.open_trades())


__all__ = ["BookEngine", "BUY", "TAKE_PROFIT_MARKET", "UNPROTECTED"]
