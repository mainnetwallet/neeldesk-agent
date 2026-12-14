"""Scanner, Position Manager, Reviewer, meeting scheduling and outcome tracking."""
from __future__ import annotations

import asyncio
import json
import logging

from ..domain import CLOSED, OPEN, REVIEWED
from ..market import indicators as ind
from ..strategy.sim import BenchmarkSim
from ..strategy.signals import Signal
from ..util import iso, new_id, now_ms
from . import context, schemas
from .llm import LLMClient
from .meeting import Meeting, prompt

log = logging.getLogger(__name__)
HORIZON_MS = 3 * 86_400_000


class Agents:
    def __init__(self, llm: LLMClient, store, market, settings, news, desk):
        self.llm, self.store, self.market, self.s, self.news, self.desk = llm, store, market, settings, news, desk
        self.meetings: dict[str, tuple[int, asyncio.Task]] = {}  # symbol -> (candle, task)
        self._tasks: set[asyncio.Task] = set()
        self._managing: set[str] = set()
        self.on_meeting = None

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def playbook(self) -> tuple[str, str]:
        rows = await self.store.find("playbook", limit=100)
        active = next((r for r in rows if r["status"] == "ACTIVE"), None)
        challenger = next((r for r in rows if r["status"] == "CHALLENGER"), None)
        return (active or {}).get("rules", ""), (challenger or {}).get("rules", "")

    # ---- meetings --------------------------------------------------------------------------------
    def request_meeting(self, symbol: str, candle_ms: int, signal: dict | None = None) -> bool:
        """One meeting per symbol and candle. A newer candle cancels a stale meeting."""
        if not self.llm.configured or not self.desk.books_on():
            return False
        if self.desk.kill["active"] or self.desk.switches["paused"]:
            return False
        books = [b for b in self.desk.books_on()
                 if symbol not in self.desk.engines[b].foreign
                 and not (self.desk.engines[b].active(symbol) and self.desk.engines[b].active(symbol).state != "ARMED")]
        if not books:
            return False
        current = self.meetings.get(symbol)
        if current and not current[1].done():
            if current[0] >= candle_ms:
                return False
            current[1].cancel()
        self.meetings[symbol] = (candle_ms, self._spawn(self._meet(symbol, candle_ms, signal, books)))
        return True

    async def _meet(self, symbol, candle_ms, signal, books) -> None:
        groups = [books] if self.desk.switches["mode"] == "mirror" else [[b] for b in books]
        # Nearest trigger first: signals before scanner ideas.
        priority = 1 if signal else 5
        champion, challenger = await self.playbook()

        async def one(group):
            meeting = Meeting(self.llm, self.store, self.market, self.s, self.news,
                              {b: self.desk.engines[b] for b in group}, symbol=symbol,
                              setup=(signal or {}).get("setup", "AGENT"), signal=signal, priority=priority,
                              playbook=champion, challenger=challenger)
            plan, record = await meeting.run()
            if plan:
                await self.desk.apply_plan(plan, [b for b in group if b in self.desk.books_on()],
                                           started_ms=record["ts"])
            await self.track_outcomes(record)
            if self.on_meeting:
                await self.on_meeting(record)

        await asyncio.gather(*(one(g) for g in groups))

    # ---- scanner ---------------------------------------------------------------------------------
    async def scan_for_candidates(self, rows: list[dict], candle_ms: int) -> None:
        if not self.llm.configured or not self.desk.books_on() or self.desk.kill["active"]:
            return
        busy = sorted({s for e in self.desk.engines.values() for s in
                       {t.symbol for t in e.trades.values()} | e.foreign})
        summaries = []
        for row in rows[: self.s.scanner_top_n]:
            series = self.market.closed(row["symbol"], "15m")
            values = ind.summary(series[-200:]) if series else {}
            summaries.append({**row, "m15": {k: values.get(k) for k in
                                             ("close", "ema20", "ema50", "rsi14", "adx14", "atr14", "structure")}})
        try:
            out = await self.llm.call(prompt("scanner")[0], json.dumps(
                {"now": iso(now_ms()), "universe": summaries, "busy_or_foreign": busy}), schemas.ScannerOut, priority=8)
        except Exception as exc:
            log.warning("scanner failed: %s", exc)
            return
        known = {r["symbol"] for r in summaries}
        for candidate in out.candidates[:2]:
            if candidate.symbol in known and candidate.symbol not in busy:
                self.request_meeting(candidate.symbol, candle_ms)

    # ---- position manager ------------------------------------------------------------------------
    async def manage_positions(self, book: str) -> None:
        engine = self.desk.engines[book]
        trades = engine.open_trades()
        if not trades or not self.llm.configured or book in self._managing:
            return
        self._managing.add(book)
        try:
            payload = {"now": iso(now_ms()), "book": book, "positions": []}
            for t in trades:
                blocks = context.market_blocks(self.market, t.symbol, self.s)
                meeting = await self.store.get("meetings", t.decision_id)
                payload["positions"].append({
                    "trade_id": t.id, "symbol": t.symbol, "direction": t.direction, "qty": t.open_qty,
                    "entry": t.entry_avg, "current_stop": t.stop_price, "bars_held": t.bars, "plan": t.plan,
                    "decision_evidence": [e for e in (meeting or {}).get("transcript", [])
                                          if e["stage"] in ("plan", "revision", "vote")],
                    "market": {k: v for k, v in blocks.items() if k in
                               ("ohlcv_15m", "indicators_15m", "indicators_1h", "order_book", "derivatives", "regime")},
                    "account": await context.account_block(engine, t.symbol, self.market, self.s)})
            out = await self.llm.call(prompt("manage")[0], json.dumps(payload, default=str), schemas.PositionOut,
                                      priority=0)
            record = {"ts": now_ms(), "book": book, "actions": []}
            for action in out.actions:
                if action.trade_id not in engine.trades:
                    continue
                result = "OK" if action.action == "HOLD" else await engine.manage(
                    action.trade_id, action.action, stop=action.stop, margin_pct=action.margin_pct,
                    close_pct=action.close_pct,
                    targets=[x.model_dump() for x in action.take_profits or []], reason=action.reason)
                record["actions"].append({**action.model_dump(mode="json"), "result": result})
            await self.store.put("pm_actions", new_id("pm"), record, ts=record["ts"])
        except Exception as exc:
            log.warning("position manager failed: %s", exc)  # exits and stops never depend on this
        finally:
            self._managing.discard(book)

    # ---- reviewer and scoring --------------------------------------------------------------------
    def on_closed(self, trade) -> None:
        self._spawn(self.review(trade.id))

    async def review(self, trade_id: str) -> None:
        doc = await self.store.get("trades", trade_id)
        if not doc or doc["state"] != CLOSED:
            return
        meeting = await self.store.get("meetings", doc["decision_id"]) or {}
        await self.score_votes(doc, meeting)
        if not self.llm.configured:
            return
        try:
            out = await self.llm.call(prompt("review")[0], json.dumps(
                {"trade": {k: v for k, v in doc.items() if k != "fills"},
                 "meeting": {k: meeting.get(k) for k in ("transcript", "votes", "plan")}}, default=str),
                schemas.ReviewOut, priority=20)
        except Exception as exc:
            log.warning("review of %s failed: %s", trade_id, exc)
            return
        await self.store.put("reviews", trade_id, {"ts": now_ms(), "trade_id": trade_id, "symbol": doc["symbol"],
                                                   "book": doc["book"], "setup": doc["setup"], "r": doc["r"],
                                                   **out.model_dump()})
        doc["state"] = REVIEWED
        await self.store.put("trades", trade_id, doc, ts=doc["created_ms"])

    async def score_votes(self, trade: dict, meeting: dict) -> None:
        won = trade["r"] > 0
        for agent, vote in (meeting.get("votes") or {}).items():
            correct = (vote["vote"] == trade["direction"]) == won
            await self.store.put("vote_scores", f"{trade['id']}:{agent}", {
                "agent": agent, "vote": vote["vote"], "confidence": vote["confidence"], "correct": correct,
                "r": trade["r"], "book": trade["book"]})

    # ---- outcomes of rejected plans and challenger plans -----------------------------------------
    async def track_outcomes(self, record: dict) -> None:
        """Remember what was refused so we can see whether the meeting filters well."""
        rows = []
        if record["status"] == "VETO" and record.get("vetoed_plan"):
            rows.append(("REJECTED", record["vetoed_plan"]))
        elif record["status"] == "NO_TRADE" and record.get("rejected_direction"):
            series = self.market.closed(record["symbol"], "15m")
            atr = ind.atr(series[-100:])[-1] if len(series) > 20 else None
            if atr:
                sign = 1 if record["rejected_direction"] == "LONG" else -1
                price = series[-1].close
                rows.append(("REJECTED", {"direction": record["rejected_direction"], "reference": True,
                                          "stop_loss": price - sign * 1.5 * atr, "take_profits": [
                                              {"r": 1, "price": None, "close_pct": 50},
                                              {"r": 2, "price": None, "close_pct": 50}]}))
        if "challenger_plan" in record:
            if record["challenger_plan"]:
                rows.append(("CHALLENGER", record["challenger_plan"]))
            champion = record.get("plan") or record.get("vetoed_plan")
            if champion:
                rows.append(("CHAMPION", champion))
        for kind, plan in rows:
            key = f"{record['decision_id']}:{kind}"
            await self.store.put("outcomes", key, {"id": key, "ts": record["ts"], "kind": kind,
                                                   "symbol": record["symbol"], "plan": plan,
                                                   "status": "PENDING", "r": None})

    async def evaluate_outcomes(self) -> None:
        for row in await self.store.find("outcomes", {"status": "PENDING"}, limit=200):
            r = simulate_plan(row["plan"], self.market.closed(row["symbol"], "15m"), row["ts"])
            expired = now_ms() - row["ts"] > HORIZON_MS
            if r is not None or expired:
                await self.store.put("outcomes", row["id"], {**row, "status": "DONE", "r": r})


def simulate_plan(plan: dict, candles: list, since_ms: int) -> float | None:
    """R multiple a plan would have made on later candles; None while unresolved or never triggered."""
    bars = [c for c in candles if c.open_time > since_ms]
    if not bars:
        return None
    sign = 1 if plan["direction"] == "LONG" else -1
    trigger = plan.get("trigger") or {"type": "MARKET"}
    start = None
    for i, c in enumerate(bars):
        kind, level = trigger["type"], trigger.get("price", 0)
        if (kind == "MARKET"
                or (kind == "CLOSE_ABOVE" and c.close > level) or (kind == "CLOSE_BELOW" and c.close < level)
                or (kind == "LIMIT_TOUCH" and (c.low <= level if sign > 0 else c.high >= level))
                or (kind == "STOP_ENTRY" and (c.high >= level if sign > 0 else c.low <= level))):
            start = i if kind == "MARKET" else i + 1
            break
    if start is None or start >= len(bars):
        return None
    entry, stop = bars[start].open, plan["stop_loss"]
    risk = (entry - stop) * sign
    if risk <= 0:
        return None
    targets = [(t["price"] if t["price"] is not None else entry + sign * (t["r"] or 1) * risk, t["close_pct"])
               for t in plan["take_profits"]]
    sim = BenchmarkSim(10_000, fee_rate=0.0005, slippage_bps=2)
    sim.submit(Signal("S1", "X", plan["direction"], bars[start].open_time, entry, stop,
                      sorted(targets, key=lambda t: sign * t[0]), 0.0, False))
    for c in bars[start:]:
        sim.on_bar("X", c)
        if sim.closed:
            return round(sim.closed[0]["r"], 4)
    return None


__all__ = ["Agents", "simulate_plan", "OPEN"]
