"""Safety self-test. Runs the real engine, desk and guard against a synthetic market and an in-memory PAPER venue.

It never reads the configured store, never uses an API key and never opens a network connection.
"""
from __future__ import annotations

import logging

from ..config import Settings
from ..domain import ARMED, LIVE, OPEN, PAPER
from ..net import guard
from ..net.rest import BinanceClient, ReadOnlyViolation
from ..store import MemoryStore
from ..trading.desk import Desk
from ..trading.engine import BookEngine
from ..trading.paper import PaperExecutor
from ..trading.validate import liquidation_price
from ..util import D
from .synthetic import SYM, make_market, plan, set_price

log = logging.getLogger(__name__)


def _settings() -> Settings:
    return Settings(neeldesk_env="demo", paper_latency_ms=0, retry_delay_s=0, paper_start_balance=D("1000"),
                    data_max_age_s=30, binance_api_key="", binance_api_secret="")


async def _rig():
    store, market, s = MemoryStore(), make_market(), _settings()
    ex = PaperExecutor(store, market, s)
    await ex.load()
    desk = Desk(store, s)
    engine = BookEngine(PAPER, ex, market, store, s, "selftest")
    desk.add_engine(engine)
    await desk.load()
    await desk.reconcile()
    return desk, engine, ex, market


async def run_selftest() -> list[dict]:
    """Returns [{name, ok, detail}]. Every check must pass."""
    results: list[dict] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        results.append({"name": name, "ok": bool(ok), "detail": detail})

    # 1. A protective stop of the right side, resting before liquidation, for LONG and SHORT.
    for direction in ("LONG", "SHORT"):
        try:
            desk, engine, ex, market = await _rig()
            t = await engine.arm(plan(direction=direction))
            stops = [o for o in await ex.open_orders() if o.type == "STOP_MARKET"]
            pos = (await ex.positions()).get(SYM)
            ok = bool(t.state == OPEN and t.protection == "PROTECTED" and pos and len(stops) == 1)
            detail = f"state={t.state} protection={t.protection} stops={len(stops)}"
            if ok:
                stop = stops[0]
                exit_side = "SELL" if direction == "LONG" else "BUY"
                entry = D(t.entry_avg)
                liq = liquidation_price(direction, entry, D(t.open_qty), D(t.margin), D("0.025"))
                long = direction == "LONG"
                right_side = stop.side == exit_side and getattr(stop, "reduce_only", True) and \
                    ((stop.price < entry) if long else (stop.price > entry))
                before_liq = (stop.price > liq) if long else (stop.price < liq)
                ok = right_side and before_liq
                detail = f"stop {stop.side} {stop.price} entry {entry} liquidation {liq:.4f}"
            record(f"{direction}: the stop is on the right side and before liquidation", ok, detail)
            if direction == "SHORT":
                break
            # 3. Kill switch path on the position just opened.
            status = await desk.kill_switch("selftest")
            flat = not await ex.positions()
            record("kill switch closes everything and verifies flat", status == "FLAT_VERIFIED" and flat,
                   f"status {status}, flat {flat}")
        except Exception as exc:
            record(f"{direction}: protected entry", False, f"{type(exc).__name__}: {exc}")

    # 2. No entry without a valid stop plan.
    try:
        desk, engine, ex, market = await _rig()
        bad = {"stop on the wrong side": dict(stop_loss=101),
               "stop beyond liquidation": dict(leverage=20, margin_pct=5, stop_loss=90)}
        problems = []
        for name, change in bad.items():
            t = await engine.arm(plan(plan_id=name.replace(" ", "-"), **change))
            if t.state != "REJECTED" or await ex.positions():
                problems.append(f"{name}: {t.state}")
        try:
            plan(stop_loss=0)
            problems.append("a plan with no stop was accepted")
        except Exception:
            pass
        record("no entry without a valid stop plan", not problems, "; ".join(problems) or "all refused")
    except Exception as exc:
        record("no entry without a valid stop plan", False, f"{type(exc).__name__}: {exc}")

    # 3b. Gates: nothing enters while paused or before reconciliation.
    try:
        desk, engine, ex, market = await _rig()
        await desk.set_paused(True)
        t = await engine.arm(plan(plan_id="paused"))
        blocked = t.state != OPEN and not await ex.positions()
        desk.reconciled[PAPER] = False
        await desk.set_paused(False)
        t2 = await engine.arm(plan(plan_id="unreconciled"))
        record("entries are blocked while paused or unreconciled",
               blocked and t2.state != OPEN and not await ex.positions(), f"{t.state}/{t2.state}")
    except Exception as exc:
        record("entries are blocked while paused or unreconciled", False, f"{type(exc).__name__}: {exc}")

    # 4. Host guard.
    checks = []
    for env, method, url in (("demo", "POST", "https://fapi.binance.com/fapi/v1/order"),
                             ("testnet", "POST", "https://fapi.binance.com/fapi/v1/algoOrder"),
                             ("demo", "GET", "https://evil.example.com/x"),
                             ("prod", "POST", "https://demo-fapi.binance.com/fapi/v1/order")):
        try:
            guard.check_rest(env, method, url)
            checks.append(f"{env} {method} {url} was allowed")
        except Exception:
            pass
    try:
        client = BinanceClient("prod", "https://fapi.binance.com", "k" * 8, "s" * 8, read_only=True)
        try:
            await client.new_order(symbol=SYM, side="BUY", type="MARKET", quantity="1")
            checks.append("a read-only client sent an order")
        except ReadOnlyViolation:
            pass
        await client.close()
    except Exception as exc:
        checks.append(f"read-only client: {type(exc).__name__}: {exc}")
    record("host guard blocks mainnet orders outside prod and unknown hosts; read-only client refuses orders",
           not checks, "; ".join(checks) or "all blocked")

    # 5. The LIVE gate itself.
    try:
        desk, *_ = await _rig()
        blocked = desk.live_blocker()
        record("the LIVE switch is refused without ALLOW_LIVE, keys and a passing preflight", bool(blocked), blocked)
    except Exception as exc:
        record("the LIVE switch is refused without ALLOW_LIVE, keys and a passing preflight", False, str(exc))
    return results


__all__ = ["run_selftest", "ARMED", "LIVE", "set_price"]
