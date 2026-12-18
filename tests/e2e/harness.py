"""Runs the real application (API, engines, desk) against a fake exchange and a fake model.

EVERYTHING SHOWN BY THIS HARNESS IS SYNTHETIC TEST DATA: invented prices, invented trades. It exists to
exercise the dashboard end to end. Nothing here is a result of NEELDESK trading.
"""
from __future__ import annotations

import asyncio
import math
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fake_llm import FakeLLM, draft  # noqa: E402
from fakes import SYM, FakeBinance, make_market, set_price, settings  # noqa: E402
from neeldesk.api.security import hash_password  # noqa: E402
from neeldesk.runtime import read_control, serve  # noqa: E402
from neeldesk.store import MemoryStore  # noqa: E402
from neeldesk.util import D, now_ms  # noqa: E402

PASSWORD = "e2e-password-123"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Harness:
    def __init__(self, tmp: Path, *, seed: bool = True, live_keys: bool = True, ticker: bool = True):
        self.tmp, self.seed, self.port, self.ticker = tmp, seed, free_port(), ticker
        self.ticker_task = None
        self.s = settings(run_dir=tmp / "run", log_dir=tmp / "log", dashboard_port=self.port, openai_api_key="sk-test-000000",
                          dashboard_password_hash=hash_password(PASSWORD), min_listing_age_days=0,
                          **({} if live_keys else {"binance_api_key": "", "binance_api_secret": ""}))
        self.market = make_market(SYM, "BTCUSDT", "ETHUSDT")
        for symbol, px in (("BTCUSDT", "104625.5"), ("ETHUSDT", "3910.8"), (SYM, "100")):
            set_price(self.market, px, symbol)
        self.fake = FakeBinance(self.market)
        self.llm = FakeLLM(plan=draft())
        self.app = None
        self.task = None
        self.url = f"http://127.0.0.1:{self.port}"

    async def _ready(self, app, auth):
        self.app = app
        for symbol, px in (("BTCUSDT", "104625.5"), ("ETHUSDT", "3910.8"), (SYM, "100")):
            set_price(app.market, px, symbol, depth="12")
        if self.ticker:
            self.ticker_task = asyncio.create_task(self._ticker(app))
        if self.seed:
            await self.populate(app)

    async def _ticker(self, app):
        """Stands in for the exchange stream: keeps prices and tape fresh, as the real feed would."""
        class _Up:
            connected = True
        app.feed.streams = [_Up()]
        base = {"BTCUSDT": 104625.5, "ETHUSDT": 3910.8, SYM: 100.0}
        n = 0
        while True:
            n += 1
            for symbol, px in base.items():
                price = px * (1 + 0.0006 * math.sin(n / 7 + len(symbol)))
                set_price(app.market, f"{price:.2f}", symbol, depth="12")
                app.market.tape[symbol].append({"ts": now_ms(), "side": "BUY" if n % 3 else "SELL", "price": f"{price:.2f}", "qty": str(1 + n % 4)})
            await asyncio.sleep(1)

    async def __aenter__(self):
        self.task = asyncio.create_task(serve(self.s, store=MemoryStore(), streams=False, transport=self.fake.transport(),
                                              llm_transport=self.llm.transport(), install_signals=False, on_ready=self._ready))
        for _ in range(150):
            if read_control(self.s) and self.app:
                return self
            if self.task.done():
                raise RuntimeError(f"server exited with {self.task.result()}")
            await asyncio.sleep(0.1)
        raise RuntimeError("server did not start")

    async def __aexit__(self, *exc):
        import httpx

        if self.ticker_task:
            self.ticker_task.cancel()

        info = read_control(self.s)
        if info:
            async with httpx.AsyncClient() as c:
                await c.post(f"{self.url}/_control/stop", headers={"X-Control-Token": info["token"]})
        await asyncio.wait_for(self.task, 30)

    # ---- synthetic data ----------------------------------------------------------------------------
    async def populate(self, app) -> None:
        store, t0 = app.store, now_ms()
        app.agents.request_meeting(SYM, 1)
        await app.agents.meetings[SYM][1]  # a real meeting through the fake model opens a real PAPER trade
        for i in range(36):  # closed PAPER trades so statistics have a sample
            net = (1.4 if i % 3 else -1.0) * (1 + (i % 5) / 10)
            closed = t0 - (40 - i) * 100_000
            await store.put("trades", f"PAPER:old{i}", {
                "id": f"PAPER:old{i}", "plan_id": f"old{i}", "decision_id": "d0", "book": "PAPER", "symbol": "ETHUSDT" if i % 2 else "BTCUSDT",
                "direction": "LONG" if i % 4 else "SHORT", "setup": "S1" if i % 2 else "S3", "plan": {}, "state": "CLOSED", "protection": "NONE",
                "created_ms": closed - 300_000, "opened_ms": closed - 240_000, "closed_ms": closed, "reason": "stop" if net < 0 else "take profit",
                "entry_avg": "100", "exit_avg": "101", "net": str(net), "net_pess": str(net - 0.1), "net_opt": str(net + 0.1), "fees": "0.05",
                "funding": "0", "realized": str(net + 0.05), "r": net, "active": False, "fills": []}, ts=closed)
        for i in range(120):  # an equity curve
            ts = t0 - (120 - i) * 60_000
            await store.put("equity", f"PAPER:{ts}", {"book": "PAPER", "ts": ts, "equity": str(1000 + 8 * math.sin(i / 9) + i * 0.15),
                                                      "wallet": "1000", "unrealized": "0"}, ts=ts)
        for i, setup in enumerate(["S0", "S1", "S2", "S3", "S4"] * 8):
            ts = t0 - (40 - i) * 900_000
            await store.put("shadow_trades", f"h{i}", {"setup": setup, "symbol": "BTCUSDT", "direction": "LONG", "net": (2.0 if i % 3 else -1.5),
                                                       "fees": 0.1, "funding": 0.0, "r": 1.0 if i % 3 else -1.0, "exit_ts": ts, "entry_ts": ts - 1}, ts=ts)
        now = now_ms()
        for i in range(30):
            app.market.tape[SYM].append({"ts": now - (30 - i) * 700, "side": "BUY" if i % 3 else "SELL", "price": str(100 + (i % 5) * 0.01), "qty": str(1 + i % 4)})
        await app.snapshot_equity()
