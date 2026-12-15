"""Both books together: switches, mirror fan-out, kill switch, reconciliation and divergence log."""
from __future__ import annotations

import asyncio
import logging

from ..config import Settings, config_hash
from ..domain import ARMED, CLOSED, EXPIRED, INVALIDATED, LIVE, OPEN, PAPER, REJECTED, TradePlan
from ..util import new_id, now_ms
from .engine import BookEngine
from .trade import Trade

log = logging.getLogger(__name__)
PREFLIGHT_MAX_AGE_MS = 24 * 3_600_000
CLOSING, FLAT_VERIFIED, FAILED_PROTECTED, FAILED_UNPROTECTED = (
    "CLOSING", "FLAT_VERIFIED", "FAILED_PROTECTED", "FAILED_UNPROTECTED")


class SwitchRefused(Exception):
    pass


class Desk:
    def __init__(self, store, settings: Settings, notify=None, clock=now_ms):
        self.store, self.s, self.notify, self.clock = store, settings, notify, clock
        self.engines: dict[str, BookEngine] = {}
        self.switches = {"paper": True, "live": False, "mode": "mirror", "paused": False}
        self.kill: dict = {"active": False, "status": ""}
        self.reconciled: dict[str, bool] = {}
        self.preflight: dict = {}

    @property
    def config_hash(self) -> str:
        return config_hash(self.s)

    def add_engine(self, engine: BookEngine) -> None:
        self.engines[engine.book] = engine
        engine.gate = lambda book=engine.book: self.gate(book)
        engine.on_state = self._on_state
        engine.notify = self.notify
        self.reconciled[engine.book] = False

    async def load(self) -> None:
        self.switches.update(await self.store.get("kv", "switches") or {})
        self.kill = await self.store.get("kv", "kill") or self.kill
        self.preflight = await self.store.get("kv", "preflight") or {}
        if self.switches["live"] and (not self.s.allow_live or LIVE not in self.engines):
            self.switches["live"] = False
            await self.log("WARNING", "SWITCH", "LIVE restored as off: ALLOW_LIVE is not true or no API keys")
        await self._save_switches()
        for engine in self.engines.values():
            await engine.load()

    async def log(self, level: str, kind: str, message: str, data: dict | None = None) -> None:
        getattr(log, {"CRITICAL": "critical", "WARNING": "warning"}.get(level, "info"))("%s: %s", kind, message)
        ts = self.clock()
        await self.store.put("events", new_id("e"), {"ts": ts, "level": level, "kind": kind, "book": "",
                                                     "symbol": "", "trade_id": "", "message": message,
                                                     "data": data or {}}, ts=ts)
        if self.notify and level in ("WARNING", "CRITICAL"):
            await self.notify(level, message)

    # ---- switches --------------------------------------------------------------------------------
    async def _save_switches(self) -> None:
        await self.store.put("kv", "switches", self.switches)

    def preflight_problem(self, *, require_fresh: bool) -> str:
        p = self.preflight
        if not p:
            return "preflight has not been run"
        if not p.get("passed"):
            return "the last preflight failed"
        if p.get("config_hash") != self.config_hash:
            return "configuration or code changed since preflight; run it again"
        if require_fresh and self.clock() - p["ts"] > PREFLIGHT_MAX_AGE_MS:
            return "preflight is older than 24 hours"
        return ""

    def live_blocker(self) -> str:
        """Why the LIVE switch cannot be turned on; empty when it can."""
        if not self.s.allow_live:
            return "ALLOW_LIVE is not true in .env"
        if LIVE not in self.engines:
            return "no Binance API key and secret configured"
        if self.kill["active"]:
            return "the kill switch is active"
        return self.preflight_problem(require_fresh=True)

    def gate(self, book: str) -> tuple[bool, str]:
        """May this book take a new entry right now?"""
        if self.kill["active"]:
            return False, "kill switch is active"
        if self.switches["paused"]:
            return False, "new entries are paused"
        if not self.switches["paper" if book == PAPER else "live"]:
            return False, f"{book} is switched off"
        if not self.reconciled.get(book):
            return False, "reconciliation has not finished"
        engine = self.engines[book]
        if engine.foreign_instance:
            return False, "another NEELDESK installation is active on this account"
        if book == LIVE:
            if not self.s.allow_live:
                return False, "ALLOW_LIVE is not true"
            problem = self.preflight_problem(require_fresh=False)
            if problem:
                return False, problem
        return True, ""

    async def set_switch(self, book: str, on: bool) -> None:
        if book == LIVE and on:
            blocker = self.live_blocker()
            if blocker:
                raise SwitchRefused(blocker)
        if book == PAPER and on and self.kill["active"]:
            raise SwitchRefused("the kill switch is active")
        self.switches["paper" if book == PAPER else "live"] = on
        await self._save_switches()
        await self.log("WARNING" if book == LIVE else "INFO", "SWITCH", f"{book} switched {'on' if on else 'off'}")
        if not on and book in self.engines:
            await self._cancel_armed(book, f"{book} switched off")

    async def set_mode(self, mode: str) -> None:
        if mode not in ("mirror", "independent"):
            raise SwitchRefused("mode must be mirror or independent")
        self.switches["mode"] = mode
        await self._save_switches()

    async def set_paused(self, paused: bool) -> None:
        self.switches["paused"] = paused
        await self._save_switches()
        await self.log("WARNING", "SWITCH", "new entries paused" if paused else "new entries resumed")

    def books_on(self) -> list[str]:
        return [b for b in self.engines if self.switches["paper" if b == PAPER else "live"]]

    # ---- plans -----------------------------------------------------------------------------------
    async def apply_plan(self, plan: TradePlan, books: list[str] | None = None,
                         started_ms: int | None = None) -> dict[str, Trade]:
        """Each book runs its own state machine for the same plan; one failing never changes the other."""
        out = {}
        for book in books or self.books_on():
            try:
                out[book] = await self.engines[book].arm(plan, started_ms)
            except Exception as exc:
                log.exception("%s could not arm plan %s", book, plan.plan_id)
                await self.log("WARNING", "PLAN", f"{book} failed to arm {plan.symbol}: {exc}")
        return out

    async def _on_state(self, t: Trade) -> None:
        other = PAPER if t.book == LIVE else LIVE
        doc = await self.store.get("trades", f"{other}:{t.plan_id}")
        if not doc:
            return
        failed, filled = (REJECTED, EXPIRED, INVALIDATED), (OPEN, CLOSED)
        pair = {t.book: (t.state, t.reason), other: (doc["state"], doc["reason"])}
        states = [s for s, _ in pair.values()]
        if any(s in failed for s in states) and any(s in filled for s in states):
            key = f"{t.plan_id}"
            if not await self.store.get("divergences", key):
                text = f"books diverged on {t.symbol}: " + "; ".join(
                    f"{b} {s} {r}".strip() for b, (s, r) in sorted(pair.items()))
                await self.store.put("divergences", key, {"ts": self.clock(), "plan_id": t.plan_id,
                                                          "symbol": t.symbol, "message": text})
                await self.log("WARNING", "DIVERGENCE", text)

    async def _cancel_armed(self, book: str, reason: str) -> None:
        engine = self.engines[book]
        for t in list(engine.trades.values()):
            if t.state == ARMED:
                await engine.close(t.id, reason)

    # ---- reconciliation --------------------------------------------------------------------------
    async def reconcile(self, books: list[str] | None = None) -> None:
        for book in books or list(self.engines):
            try:
                report = await self.engines[book].reconcile()
            except Exception as exc:
                self.reconciled[book] = False
                await self.log("WARNING", "RECONCILE", f"{book} reconciliation failed: {type(exc).__name__}: {exc}")
                continue
            if not self.reconciled[book]:
                await self.log("INFO", "RECONCILE", f"{book} reconciled", report)
            self.reconciled[book] = True

    # ---- kill switch and close-all ---------------------------------------------------------------
    async def close_all_live(self) -> None:
        """Turn LIVE off and close every LIVE position."""
        await self.set_switch(LIVE, False)
        engine = self.engines.get(LIVE)
        if engine:
            for t in list(engine.trades.values()):
                await engine.close(t.id, "close all LIVE")

    async def kill_switch(self, source: str) -> str:
        """Independent of the AI: block entries, cancel, turn LIVE off, close until verified flat."""
        symbols = {b: sorted({t.symbol for t in e.trades.values() if t.state != ARMED})
                   for b, e in self.engines.items()}
        if self.kill["active"]:
            symbols = {b: sorted(set(symbols.get(b, [])) | set(self.kill.get("symbols", {}).get(b, [])))
                       for b in self.engines}
        self.kill = {"active": True, "status": CLOSING, "ts": self.clock(), "source": source, "symbols": symbols}
        await self.store.put("kv", "kill", self.kill)  # persisted first so a restart resumes it
        self.switches["live"] = False
        await self._save_switches()
        await self.log("CRITICAL", "KILL", f"kill switch activated from {source}")
        return await self.run_kill()

    async def run_kill(self, attempts: int = 5) -> str:
        flat, protected = False, True
        for attempt in range(attempts):
            for engine in self.engines.values():
                for t in list(engine.trades.values()):
                    try:
                        await engine.close(t.id, "kill switch")
                    except Exception:
                        log.exception("kill switch: close %s failed", t.id)
            flat, protected = True, True
            for book, engine in self.engines.items():
                if engine.trades:
                    flat = False
                    protected &= engine.all_protected()
                try:
                    held = await engine.ex.positions()
                except Exception as exc:
                    log.warning("kill switch: %s positions unavailable: %s", book, exc)
                    flat = False
                    continue
                residual = set(self.kill.get("symbols", {}).get(book, [])) & set(held)
                if residual:
                    flat = False
                    if not {t.symbol for t in engine.trades.values()} >= residual:
                        protected = False  # the venue shows a position we no longer track
            if flat:
                break
            await asyncio.sleep(self.s.retry_delay_s * (attempt + 1))
        status = FLAT_VERIFIED if flat else (FAILED_PROTECTED if protected else FAILED_UNPROTECTED)
        changed = status != self.kill.get("status")
        self.kill["status"] = status
        await self.store.put("kv", "kill", self.kill)
        if changed:
            await self.log("INFO" if flat else "CRITICAL", "KILL", f"kill switch status {status}")
        return status

    async def reset_kill(self) -> None:
        if self.kill["active"] and self.kill["status"] != FLAT_VERIFIED:
            raise SwitchRefused(f"positions are not verified flat (status {self.kill['status']})")
        self.kill = {"active": False, "status": ""}
        await self.store.put("kv", "kill", self.kill)
        await self.log("WARNING", "KILL", "kill switch reset; LIVE stays off")

    # ---- loop ------------------------------------------------------------------------------------
    async def tick(self) -> None:
        pending = [b for b, ok in self.reconciled.items() if not ok]
        if pending:
            await self.reconcile(pending)
        if self.kill["active"] and self.kill["status"] != FLAT_VERIFIED:
            await self.run_kill(attempts=1)
        for engine in self.engines.values():
            await engine.tick()
