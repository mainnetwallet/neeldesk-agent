"""Routed WebSocket streams: /public, /market and /private each on their own connection."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Awaitable, Callable

import websockets

from . import guard

log = logging.getLogger(__name__)

PRIVATE_EVENTS = "ORDER_TRADE_UPDATE/ACCOUNT_UPDATE/ALGO_UPDATE/MARGIN_CALL/listenKeyExpired"
MAX_STREAMS = 200


def category(stream: str) -> str:
    """Which routed endpoint serves a market stream."""
    name = stream.split("@", 1)[1] if "@" in stream else stream
    if name.startswith("depth") or name in ("bookTicker", "!bookTicker"):
        return "public"
    return "market"


def build_urls(base: str, streams: list[str]) -> list[tuple[str, str]]:
    """Group streams by category; never mix categories on one connection."""
    grouped: dict[str, list[str]] = {}
    for s in streams:
        grouped.setdefault(category(s), []).append(s)
    urls = []
    for cat, items in sorted(grouped.items()):
        for i in range(0, len(items), MAX_STREAMS):
            urls.append((cat, f"{base}/{cat}/stream?streams={'/'.join(items[i:i + MAX_STREAMS])}"))
    return urls


def private_url(base: str, listen_key: str) -> str:
    return f"{base}/private/ws?listenKey={listen_key}&events={PRIVATE_EVENTS}"


class Stream:
    """One auto-reconnecting connection."""

    def __init__(self, env: str, url_factory: Callable[[], Awaitable[str]],
                 on_message: Callable[[dict], Awaitable[None]], name: str,
                 on_connect: Callable[[], Awaitable[None]] | None = None):
        self.env, self.url_factory, self.on_message = env, url_factory, on_message
        self.name, self.on_connect = name, on_connect
        self.connected = False
        self.last_message = 0.0
        self.reconnects = 0
        self._ws = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"ws-{self.name}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self.connected = False

    async def reconnect(self) -> None:
        if self._ws is not None:
            await self._ws.close()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                url = await self.url_factory()
                guard.check_ws(self.env, url)
                async with websockets.connect(url, ping_interval=180, ping_timeout=600,
                                              max_size=4 * 1024 * 1024) as ws:
                    self._ws, self.connected, delay = ws, True, 1.0
                    if self.on_connect:
                        await self.on_connect()
                    async for raw in ws:
                        self.last_message = time.time()
                        try:
                            await self.on_message(json.loads(raw))
                        except Exception:
                            log.exception("stream %s: handler failed", self.name)
            except asyncio.CancelledError:
                raise
            except guard.GuardError:
                log.critical("stream %s: URL refused by host guard", self.name)
                raise
            except Exception as exc:
                log.warning("stream %s disconnected: %s", self.name, type(exc).__name__)
            self.connected, self._ws = False, None
            self.reconnects += 1
            await asyncio.sleep(delay + random.random())
            delay = min(delay * 2, 60)
