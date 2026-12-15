import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fakes import SYM, FakeBinance, make_market, set_price, settings  # noqa: E402
from neeldesk.config import config_hash  # noqa: E402
from neeldesk.net.rest import BinanceClient  # noqa: E402
from neeldesk.store import MemoryStore  # noqa: E402
from neeldesk.trading.desk import Desk  # noqa: E402
from neeldesk.trading.engine import BookEngine  # noqa: E402
from neeldesk.trading.live import LiveExecutor  # noqa: E402
from neeldesk.trading.paper import PaperExecutor  # noqa: E402
from neeldesk.util import D, now_ms  # noqa: E402


class Rig:
    """One book on one executor, driven by hand."""

    def __init__(self, kind, store, market, s, desk, engine, venue):
        self.kind, self.store, self.market, self.s, self.desk, self.engine, self.venue = (
            kind, store, market, s, desk, engine, venue)
        self.alerts: list[tuple[str, str]] = []

    async def price(self, value, depth="1000"):
        set_price(self.market, value, depth=depth)
        if self.kind == "paper":
            await self.venue.on_mark(SYM)
        else:
            self.venue.on_mark(SYM)
        await self.engine.on_price(SYM)
        await self.engine.tick()

    async def positions(self):
        return await self.engine.ex.positions()

    async def stops(self):
        return [o for o in await self.engine.ex.open_orders() if o.type == "STOP_MARKET"]

    async def targets(self):
        return [o for o in await self.engine.ex.open_orders() if o.type == "TAKE_PROFIT_MARKET"]

    async def trade(self, plan_id="p1"):
        return await self.store.get("trades", f"{self.engine.book}:{plan_id}")

    async def events(self, kind):
        return [e for e in await self.store.find("events") if e["kind"] == kind]

    async def restart(self):
        """A new process over the same database and the same venue."""
        return await build(self.kind, store=self.store, market=self.market, s=self.s,
                           venue=self.venue if self.kind == "live" else None)


async def new_store():
    """MemoryStore by default. With NEELDESK_TEST_STORE=pg the same tests run against PostgreSQL."""
    import os

    if os.environ.get("NEELDESK_TEST_STORE") == "pg":
        from neeldesk.store import PgStore

        store = PgStore(os.environ["TEST_DATABASE_URL"])
        await store.open()
        await store.migrate()
        await store.pool.execute("truncate docs")
        return store
    return MemoryStore()


async def build(kind="paper", *, store=None, market=None, s=None, venue=None) -> Rig:
    store = store or await new_store()
    market = market or make_market()
    s = s or settings()
    desk = Desk(store, s)
    if kind == "paper":
        ex = PaperExecutor(store, market, s)
        await ex.load()
        venue = ex
        engine = BookEngine("PAPER", ex, market, store, s, "abcd1234")
    else:
        venue = venue or FakeBinance(market)
        client = BinanceClient(s.neeldesk_env, s.binance_rest_url, s.binance_api_key, s.binance_api_secret,
                               transport=venue.transport())
        engine = BookEngine("LIVE", LiveExecutor(client, s), market, store, s, "abcd1234")
    desk.add_engine(engine)
    rig = Rig(kind, store, market, s, desk, engine, venue)

    async def notify(level, message):
        rig.alerts.append((level, message))

    desk.notify = engine.notify = notify
    if kind == "live" and not await store.get("kv", "switches"):
        await store.put("kv", "preflight", {"ts": now_ms(), "passed": True, "config_hash": config_hash(s)})
        await store.put("kv", "switches", {"paper": False, "live": True, "mode": "mirror", "paused": False})
    await desk.load()
    await desk.reconcile()
    return rig


@pytest.fixture(params=["paper", "live"])
async def rig(request):
    return await build(request.param)


@pytest.fixture
def make_rig():
    return build


__all__ = ["D", "SYM"]
