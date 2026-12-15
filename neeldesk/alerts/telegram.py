"""Telegram alerts and commands. Only whitelisted chat IDs are obeyed."""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

from ..config import Settings

log = logging.getLogger(__name__)
HELP = "/status  /pause  /resume  /closeall  /kill"


class Telegram:
    def __init__(self, settings: Settings, app, transport=None):
        self.s, self.app = settings, app
        self.http = httpx.AsyncClient(timeout=40, transport=transport)
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.pending: dict[int, float] = {}  # chat -> time /closeall was asked
        self.offset = 0

    @property
    def enabled(self) -> bool:
        return bool(self.s.telegram_bot_token and self.s.chat_ids)

    async def close(self) -> None:
        await self.http.aclose()

    async def alert(self, level: str, message: str) -> None:
        """Never blocks the trading loop."""
        if self.enabled and not self.queue.full():
            self.queue.put_nowait(f"{level}: {message}")

    async def _call(self, method: str, **params):
        url = f"https://api.telegram.org/bot{self.s.telegram_bot_token}/{method}"
        resp = await self.http.post(url, json=params)
        resp.raise_for_status()
        return resp.json().get("result")

    async def send(self, chat: int, text: str) -> None:
        try:
            await self._call("sendMessage", chat_id=chat, text=text[:4000])
        except Exception as exc:
            log.warning("telegram send failed: %s", type(exc).__name__)

    async def _sender(self) -> None:
        while True:
            text = await self.queue.get()
            for chat in self.s.chat_ids:
                await self.send(chat, text)

    async def run(self) -> None:
        sender = asyncio.create_task(self._sender())
        try:
            while True:
                try:
                    for update in await self._call("getUpdates", offset=self.offset, timeout=30) or []:
                        self.offset = update["update_id"] + 1
                        await self.handle(update.get("message") or {})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("telegram poll failed: %s", type(exc).__name__)
                    await asyncio.sleep(10)
        finally:
            sender.cancel()

    async def handle(self, message: dict) -> str | None:
        chat = message.get("chat", {}).get("id")
        text = (message.get("text") or "").strip()
        if chat not in self.s.chat_ids:
            if text:
                log.warning("telegram command from a chat that is not whitelisted was ignored")
            return None
        command = text.split("@")[0].lower()
        desk = self.app.desk
        asked = self.pending.pop(chat, 0)
        if command == "confirm" and time.monotonic() - asked < 60:
            await desk.set_paused(True)
            for engine in desk.engines.values():
                for trade in list(engine.trades.values()):
                    await engine.close(trade.id, "telegram /closeall")
            left = sum(len(e.trades) for e in desk.engines.values())
            reply = ("All positions closed." if not left else f"{left} still open, check the dashboard.") + \
                " New entries are paused; /resume to continue."
        elif command == "/status":
            lines = [f"switches: {desk.switches}", f"kill: {desk.kill.get('status') or 'off'}"]
            for book, engine in desk.engines.items():
                try:
                    account = await engine.ex.account()
                    lines.append(f"{book}: equity {account.equity:.4f} USDT, open {len(engine.open_trades())}, "
                                 f"protected {engine.all_protected()}")
                except Exception:
                    lines.append(f"{book}: account unavailable")
            reply = "\n".join(lines)
        elif command == "/pause":
            await desk.set_paused(True)
            reply = "New entries paused. Open positions stay managed."
        elif command == "/resume":
            await desk.set_paused(False)
            reply = "New entries resumed."
        elif command == "/closeall":
            self.pending[chat] = time.monotonic()
            reply = "Reply CONFIRM within 60 seconds to close every NEELDESK position (PAPER and LIVE)."
        elif command == "/kill":
            status = await desk.kill_switch("telegram")
            reply = f"Kill switch: {status}"
        else:
            reply = HELP
        await self.send(chat, reply)
        return reply
