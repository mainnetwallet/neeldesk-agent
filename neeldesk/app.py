"""Wires everything together and runs the loops. Exits and protection never wait for the AI."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from decimal import Decimal

from . import __version__
from .ai.desk_agents import Agents
from .ai.llm import LLMClient
from .alerts.telegram import Telegram
from .config import Settings, config_hash
from .domain import ARMED, CLOSED, LIVE, OPEN, PAPER, REVIEWED
from .market.data import MarketData
from .market.feed import MarketFeed
from .market.news import NewsProvider
from .market.scanner import Scanner
from .net import guard
from .net.rest import BinanceClient
from .net.ws import Stream, private_url
from .strategy.shadow import ShadowBook
from .trading.desk import Desk
from .trading.engine import BookEngine
from .trading.live import LiveExecutor
from .trading.paper import PaperExecutor
from .util import D, day_start_ms, now_ms

log = logging.getLogger(__name__)
MAJORS = ["BTCUSDT", "ETHUSDT"]


class App:
    def __init__(self, settings: Settings, store, *, transport=None, llm_transport=None, streams: bool = True):
        self.s, self.store, self.streams_enabled = settings, store, streams
        guard.check_env_urls(settings.neeldesk_env, settings.binance_rest_url, settings.binance_ws_url)
        self.market = MarketData()
        self.public = BinanceClient(settings.neeldesk_env, settings.binance_rest_url, settings.binance_api_key,
                                    settings.binance_api_secret, recv_window=settings.recv_window,
                                    read_only=True, transport=transport)
        self.has_keys = bool(settings.binance_api_key and settings.binance_api_secret)
        self.trading = BinanceClient(settings.neeldesk_env, settings.binance_rest_url, settings.binance_api_key,
                                     settings.binance_api_secret, recv_window=settings.recv_window,
                                     transport=transport) if self.has_keys else None
        self.feed = MarketFeed(self.public, self.market, settings.neeldesk_env, settings.binance_ws_url,
                               self.on_candle, self.on_price, self.on_trade)
        self.scanner = Scanner(self.public, self.market, settings)
        self.telegram = Telegram(settings, self)
        self.desk = Desk(store, settings, notify=self.telegram.alert)
        self.llm = LLMClient(settings, llm_transport)
        self.news = NewsProvider(settings)
        self.shadow = ShadowBook(store, self.market, settings)
        self.agents = Agents(self.llm, store, self.market, settings, self.news, self.desk)
        self.paper: PaperExecutor | None = None
        self.instance_id = ""
        self.universe: list[str] = []
        self.user_stream: Stream | None = None
        self.user_stream_ok = False
        self.started_ms = now_ms()
        self.live_ledger: dict = {}
        self._tasks: set[asyncio.Task] = set()
        self._throttle: dict[str, float] = {}
        self._scan_candle = 0
        self._managed_candle = 0
        self._live_reader: BinanceClient | None = None

    def spawn(self, coro, name: str = "") -> asyncio.Task:
        task = asyncio.create_task(coro, name=name or None)
        self._tasks.add(task)

        def done(t):
            self._tasks.discard(t)
            if not t.cancelled() and t.exception():
                log.error("task %s failed", t.get_name(), exc_info=t.exception())

        task.add_done_callback(done)
        return task

    # ---- start-up --------------------------------------------------------------------------------
    async def build(self) -> None:
        """Everything except background loops. Used by start, the offline kill switch and tests."""
        doc = await self.store.get("kv", "instance")
        if not doc:
            doc = {"id": secrets.token_hex(4)}
            await self.store.put("kv", "instance", doc)
        self.instance_id = doc["id"]
        for key, value in (await self.store.get("kv", "runtime_settings") or {}).items():
            if hasattr(self.s, key):
                setattr(self.s, key, value)  # changed from the dashboard earlier; the file is not rewritten
        log.info("NEELDESK %s instance %s env %s", __version__, self.instance_id, self.s.neeldesk_env)
        for key, value in self.s.overrides().items():
            log.info("setting override: %s=%s", key, value)

        live_executor = None
        if self.trading:
            live_executor = LiveExecutor(self.trading, self.s)

        async def paper_rules(symbol):
            """PAPER uses the account's real brackets and fee rates when a key is available."""
            if not live_executor:
                return None
            try:
                return await live_executor.rules(symbol)
            except Exception as exc:
                log.debug("account rules unavailable for %s: %s", symbol, exc)
                return None

        self.paper = PaperExecutor(self.store, self.market, self.s, client=self.public, rules_provider=paper_rules)
        await self.paper.load()
        self._add_engine(PaperExecutor.book, self.paper)
        if live_executor:
            self._add_engine(LIVE, live_executor)

        async def paper_changed(symbol):
            # Spawned: the engine may be the caller and already holds its lock.
            self.spawn(self.desk.engines[PAPER].on_venue_event(symbol))

        self.paper.on_change = paper_changed
        await self.desk.load()
        await self.shadow.load()

    def _add_engine(self, book, executor) -> None:
        engine = BookEngine(book, executor, self.market, self.store, self.s, self.instance_id,
                            on_closed=self.agents.on_closed)
        self.desk.add_engine(engine)

    def held_symbols(self) -> set[str]:
        held = {t.symbol for e in self.desk.engines.values() for t in e.trades.values()}
        if self.paper:
            held |= set(self.paper.pos)
        held |= set(self.shadow.sim.positions) | {s for s, legs in self.shadow.s0.legs.items() if legs}
        return held

    async def refresh_universe(self) -> None:
        self.universe = await self.scanner.scan()
        wanted = set(self.universe) | self.held_symbols() | set(MAJORS)
        wanted = [s for s in wanted if s in self.market.symbols]
        if self.streams_enabled:
            await self.feed.watch(wanted)
        else:
            for symbol in wanted:
                await self.feed.backfill(symbol)

    async def start(self) -> None:
        await self.build()
        try:
            await self.public.sync_time()
            if self.trading:
                self.trading.time_offset = self.public.time_offset
            await self.feed.refresh_exchange_info()
            await self.refresh_universe()
            await self.paper.catch_up()
        except Exception as exc:
            await self.desk.log("CRITICAL", "STARTUP", f"market data unavailable: {type(exc).__name__}: {exc}")
        await self.desk.reconcile()  # no new entry is possible until this succeeds
        if self.trading and self.streams_enabled:
            self._start_user_stream()
        self.spawn(self._loop(self.desk.tick, 1), "tick")
        self.spawn(self._loop(self._slow, 15), "slow")
        self.spawn(self._loop(self._periodic, 60), "periodic")
        self.spawn(self._loop(self._scan, 300), "scan")
        self.spawn(self._detect_model(), "model")
        self.spawn(self._check_permissions(), "permissions")
        if self.telegram.enabled:
            self.spawn(self.telegram.run(), "telegram")

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.agents.stop()
        await self.feed.stop()
        if self.user_stream:
            await self.user_stream.stop()
        for client in (self.public, self.trading):
            if client:
                await client.close()
        await self.llm.close()
        await self.telegram.close()

    async def _loop(self, fn, every: float) -> None:
        while True:
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("loop %s failed", fn.__name__)
            await asyncio.sleep(every)

    async def _detect_model(self) -> None:
        if not self.llm.configured:
            await self.desk.log("WARNING", "AI", "OPENAI_API_KEY is not set: no meetings, no new AI plans")
            return
        try:
            caps = await self.llm.detect()
            log.info("model %s via %s, effort %s, max output %s", caps.model, caps.api, caps.effort, caps.max_output)
        except Exception as exc:
            await self.desk.log("CRITICAL", "AI", f"model check failed: {exc}")

    async def _check_permissions(self) -> None:
        if not self.trading or self.s.neeldesk_env != "prod":
            return
        try:
            r = await self.public.api_restrictions()
            if r.get("enableWithdrawals"):
                await self.desk.log("CRITICAL", "KEY", "the API key has withdrawals enabled: disable it")
            if not r.get("ipRestrict"):
                await self.desk.log("WARNING", "KEY", "the API key has no IP whitelist")
        except Exception as exc:
            log.warning("could not read key permissions: %s", exc)

    # ---- user data stream ------------------------------------------------------------------------
    def _start_user_stream(self) -> None:
        async def url():
            return private_url(self.s.binance_ws_url, await self.trading.listen_key())

        async def connected():
            self.user_stream_ok = True
            self.spawn(self.desk.reconcile([LIVE]))  # whatever happened while disconnected

        self.user_stream = Stream(self.s.neeldesk_env, url, self.on_user_event, "private", connected)
        self.user_stream.start()

        async def keepalive():
            await self.trading.keepalive_listen_key()

        async def later():
            await asyncio.sleep(1500)
            await self._loop(keepalive, 1800)

        self.spawn(later(), "listenkey")

    async def on_user_event(self, message: dict) -> None:
        data = message.get("data", message)
        event, engine = data.get("e"), self.desk.engines.get(LIVE)
        if not engine:
            return
        if event == "listenKeyExpired":
            await self.user_stream.reconnect()
            return
        o = data.get("o") or {}
        if event in ("ORDER_TRADE_UPDATE", "ALGO_UPDATE"):
            cid = o.get("c") or o.get("caid")
            if cid:
                await engine.saw_client_id(cid)
            if event == "ALGO_UPDATE" and o.get("X") in ("REJECTED", "EXPIRED"):
                await engine.event("WARNING", "ALGO_UPDATE", f"{cid} {o.get('X')} {o.get('rm', '')}",
                                   symbol=o.get("s", ""))
            if o.get("s"):
                self.spawn(engine.on_venue_event(o["s"]))
        elif event == "ACCOUNT_UPDATE":
            for p in data.get("a", {}).get("P", []):
                self.spawn(engine.on_venue_event(p["s"]))
        elif event == "MARGIN_CALL":
            await engine.event("CRITICAL", "MARGIN_CALL", "margin call received from the exchange")

    # ---- market callbacks ------------------------------------------------------------------------
    async def on_price(self, symbol: str) -> None:
        await self.paper.on_mark(symbol)
        for engine in self.desk.engines.values():
            if engine.active(symbol):
                await engine.on_price(symbol)

    async def on_trade(self, symbol: str, price: Decimal, qty: Decimal, side: str) -> None:
        await self.paper.on_trade(symbol, price, qty)
        if time.monotonic() - self._throttle.get(symbol, 0) < 0.25:
            return
        self._throttle[symbol] = time.monotonic()
        for engine in self.desk.engines.values():
            if engine.active(symbol):
                await engine.on_price(symbol)

    async def on_candle(self, symbol: str, tf: str, candle) -> None:
        for engine in self.desk.engines.values():
            await engine.on_candle(symbol, tf, candle)
        signals = await self.shadow.on_candle(symbol, tf, candle)
        if symbol in self.universe:
            for signal in signals:
                self.agents.request_meeting(symbol, candle.close_time, signal.to_dict())
        if tf == "15m" and candle.close_time > self._managed_candle:
            self._managed_candle = candle.close_time
            self.spawn(self._after_close(candle.close_time))

    async def _after_close(self, candle_ms: int) -> None:
        await asyncio.sleep(3)  # let every symbol's candle arrive
        for book in self.desk.engines:
            self.spawn(self.agents.manage_positions(book))
        if candle_ms > self._scan_candle:
            self._scan_candle = candle_ms
            await self.refresh_universe()
            await self.agents.scan_for_candidates(self.scanner.rows, candle_ms)
            await self.agents.evaluate_outcomes()

    async def _scan(self) -> None:
        await self.refresh_universe()

    async def _slow(self) -> None:
        self.desk.preflight = await self.store.get("kv", "preflight") or {}
        for symbol in list(self.feed.symbols):
            if not self.streams_enabled or not self.feed.connected:
                await self.feed.poll_symbol(symbol)  # REST fallback keeps data honest while WS is down

    async def _periodic(self) -> None:
        if now_ms() - self.market.symbols_ts > 6 * 3_600_000:
            await self.feed.refresh_exchange_info()
        await self.public.sync_time()
        if self.trading:
            self.trading.time_offset = self.public.time_offset
        for symbol in list(self.feed.symbols):
            try:
                await self.feed._open_interest(symbol)
                await self.feed._long_short(symbol)
            except Exception as exc:
                log.debug("derivatives poll %s: %s", symbol, exc)
        if LIVE in self.desk.engines:
            await self.desk.reconcile([LIVE])
        await self.snapshot_equity()

    # ---- equity and the LIVE ledger --------------------------------------------------------------
    async def snapshot_equity(self) -> None:
        for book, engine in self.desk.engines.items():
            try:
                account = await engine.ex.account()
            except Exception as exc:
                log.debug("%s account unavailable: %s", book, exc)
                continue
            ts = now_ms()
            await self.store.put("equity", f"{book}:{ts}", {"book": book, "ts": ts, "equity": account.equity,
                                                            "wallet": account.wallet,
                                                            "unrealized": account.unrealized}, ts=ts)
            if book == LIVE:
                await self._ledger(account)

    async def _ledger(self, account) -> None:
        """Show that realised, unrealised, fees and funding add up to the exchange's equity."""
        base = await self.store.get("kv", "live_baseline")
        if not base:
            base = {"ts": now_ms(), "wallet": str(account.wallet)}
            await self.store.put("kv", "live_baseline", base)
        rows, cursor = [], base["ts"]
        for _ in range(20):
            batch = await self.trading.income(start=cursor, limit=1000)
            rows += batch
            if len(batch) < 1000:
                break
            cursor = int(batch[-1]["time"]) + 1
        names = {"REALIZED_PNL": "realized", "COMMISSION": "fees", "FUNDING_FEE": "funding", "TRANSFER": "transfers"}
        sums = {v: Decimal(0) for v in (*names.values(), "other")}
        other_assets = set()
        for r in rows:
            if r.get("asset", "USDT") != "USDT":
                other_assets.add(r["asset"])
                continue
            sums[names.get(r["incomeType"], "other")] += D(r["income"])
        expected = D(base["wallet"]) + sum(sums.values()) + account.unrealized
        difference = account.equity - expected
        self.live_ledger = {"since": base["ts"], "baseline": base["wallet"], **{k: str(v) for k, v in sums.items()},
                            "unrealized": str(account.unrealized), "expected_equity": str(expected),
                            "exchange_equity": str(account.equity), "difference": str(difference),
                            "other_assets": sorted(other_assets), "flag": abs(difference) > Decimal("0.01")}

    @property
    def config_hash(self) -> str:
        return config_hash(self.s)


__all__ = ["App", "ARMED", "CLOSED", "OPEN", "REVIEWED", "day_start_ms"]
