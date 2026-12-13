"""Binance USD-M REST client. Verified endpoint list is recorded in DECISIONS.md."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from . import guard

log = logging.getLogger(__name__)


class BinanceError(Exception):
    def __init__(self, status: int, code: int, msg: str):
        super().__init__(f"HTTP {status} code {code}: {msg}")
        self.status, self.code, self.msg = status, code, msg


class UnknownStatus(Exception):
    """A state-changing request may or may not have executed. Query before doing anything else."""


class RateLimited(BinanceError):
    pass


class RegionBlocked(BinanceError):
    pass


class ReadOnlyViolation(Exception):
    pass


class BinanceClient:
    def __init__(self, env: str, base_url: str, key: str = "", secret: str = "", *,
                 recv_window: int = 5000, read_only: bool = False,
                 transport: httpx.AsyncBaseTransport | None = None):
        guard.check_rest(env, "GET", base_url)
        self.env, self.base_url = env, base_url.rstrip("/")
        self._key, self._secret = key, secret
        self.recv_window, self.read_only = recv_window, read_only
        self.time_offset = 0
        self.banned_until = 0.0
        self.used_weight = 0
        self.last_latency_ms = 0.0
        self._http = httpx.AsyncClient(transport=transport, timeout=15, follow_redirects=False)

    async def close(self) -> None:
        await self._http.aclose()

    def _sign(self, params: dict[str, Any]) -> str:
        params["recvWindow"] = self.recv_window
        params["timestamp"] = int(time.time() * 1000) + self.time_offset
        query = urlencode(params)
        sig = hmac.new(self._secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        return f"{query}&signature={sig}"

    async def request(self, method: str, path: str, params: dict[str, Any] | None = None, *,
                      signed: bool = False, keyed: bool = False, base: str | None = None,
                      retries: int = 3) -> Any:
        url = (base or self.base_url) + path
        guard.check_rest(self.env, method, url)
        if self.read_only and method != "GET":
            raise ReadOnlyViolation(f"{method} {path} refused: client is read-only")
        mutating = method != "GET"
        attempts = 1 if mutating else retries
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(1, attempts + 1):
            wait = self.banned_until - time.monotonic()
            if wait > 0:
                # Closing and cancelling must still be tried; anything else waits out the ban.
                if wait > 30 or mutating:
                    if not (mutating and str(clean.get("reduceOnly", "")).lower() == "true"):
                        raise RateLimited(429, -1003, f"backing off for {wait:.0f}s")
                else:
                    await asyncio.sleep(wait)
            query = self._sign(dict(clean)) if signed else urlencode(clean)
            headers = {"X-MBX-APIKEY": self._key} if (signed or keyed) else {}
            full = f"{url}?{query}" if query else url
            started = time.monotonic()
            try:
                resp = await self._http.request(method, full, headers=headers)
            except httpx.HTTPError as exc:
                if mutating:
                    raise UnknownStatus(f"{method} {path}: {type(exc).__name__}") from None
                if attempt == attempts:
                    raise BinanceError(0, -1, f"network error: {type(exc).__name__}") from None
                await asyncio.sleep(0.4 * 2 ** attempt)
                continue
            self.last_latency_ms = (time.monotonic() - started) * 1000
            self.used_weight = int(resp.headers.get("x-mbx-used-weight-1m", self.used_weight) or 0)
            if resp.status_code < 300:
                return resp.json()
            try:
                body = resp.json()
                code, msg = int(body.get("code", 0)), str(body.get("msg", ""))
            except ValueError:
                code, msg = 0, resp.text[:200]
            status = resp.status_code
            if status in (429, 418):
                retry_after = float(resp.headers.get("retry-after", 60 if status == 429 else 300))
                self.banned_until = time.monotonic() + retry_after
                log.warning("binance rate limit %s, backing off %ss", status, retry_after)
                raise RateLimited(status, code, msg)
            if status == 451:
                raise RegionBlocked(status, code, msg or "region blocked")
            if code == -1021 and attempt < attempts:
                await self.sync_time()
                continue
            unknown = code == -1007 or (status >= 500 and "Service Unavailable" not in msg
                                        and "Internal error" not in msg and code != -1008)
            if mutating and unknown:
                raise UnknownStatus(f"{method} {path}: HTTP {status} {msg}")
            if status >= 500 and attempt < attempts:
                await asyncio.sleep(0.4 * 2 ** attempt)
                continue
            raise BinanceError(status, code, msg)
        raise BinanceError(0, -1, "retries exhausted")

    # ---- market data -------------------------------------------------------------------------
    async def sync_time(self) -> int:
        t0 = time.time() * 1000
        server = (await self.request("GET", "/fapi/v1/time"))["serverTime"]
        self.time_offset = int(server - (t0 + time.time() * 1000) / 2)
        return self.time_offset

    async def exchange_info(self):
        return await self.request("GET", "/fapi/v1/exchangeInfo")

    async def klines(self, symbol, interval, limit=500, start=None, end=None):
        return await self.request("GET", "/fapi/v1/klines", {
            "symbol": symbol, "interval": interval, "limit": limit, "startTime": start, "endTime": end})

    async def depth(self, symbol, limit=20):
        return await self.request("GET", "/fapi/v1/depth", {"symbol": symbol, "limit": limit})

    async def tickers_24h(self):
        return await self.request("GET", "/fapi/v1/ticker/24hr")

    async def book_tickers(self):
        return await self.request("GET", "/fapi/v1/ticker/bookTicker")

    async def premium_index(self, symbol=None):
        return await self.request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})

    async def funding_history(self, symbol, start=None, limit=100):
        return await self.request("GET", "/fapi/v1/fundingRate",
                                  {"symbol": symbol, "startTime": start, "limit": limit})

    async def open_interest_hist(self, symbol, period="15m", limit=96):
        return await self.request("GET", "/futures/data/openInterestHist",
                                  {"symbol": symbol, "period": period, "limit": limit})

    async def long_short_ratio(self, symbol, period="15m", limit=30):
        return await self.request("GET", "/futures/data/globalLongShortAccountRatio",
                                  {"symbol": symbol, "period": period, "limit": limit})

    async def taker_ratio(self, symbol, period="15m", limit=30):
        return await self.request("GET", "/futures/data/takerlongshortRatio",
                                  {"symbol": symbol, "period": period, "limit": limit})

    # ---- account (signed) --------------------------------------------------------------------
    async def account(self):
        return await self.request("GET", "/fapi/v3/account", signed=True)

    async def positions(self):
        return await self.request("GET", "/fapi/v3/positionRisk", signed=True)

    async def position_mode(self):
        return await self.request("GET", "/fapi/v1/positionSide/dual", signed=True)

    async def leverage_brackets(self, symbol=None):
        return await self.request("GET", "/fapi/v1/leverageBracket", {"symbol": symbol}, signed=True)

    async def commission_rate(self, symbol):
        return await self.request("GET", "/fapi/v1/commissionRate", {"symbol": symbol}, signed=True)

    async def api_restrictions(self):
        """Key permissions. Mainnet only; demo/testnet have no such endpoint."""
        return await self.request("GET", "/sapi/v1/account/apiRestrictions", signed=True,
                                  base="https://api.binance.com")

    async def set_leverage(self, symbol, leverage):
        return await self.request("POST", "/fapi/v1/leverage",
                                  {"symbol": symbol, "leverage": leverage}, signed=True)

    async def set_isolated(self, symbol):
        try:
            return await self.request("POST", "/fapi/v1/marginType",
                                      {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
        except BinanceError as exc:
            if exc.code != -4046:  # "No need to change margin type."
                raise

    # ---- orders -------------------------------------------------------------------------------
    async def new_order(self, **params):
        return await self.request("POST", "/fapi/v1/order", params, signed=True)

    async def get_order(self, symbol, client_id=None, order_id=None):
        return await self.request("GET", "/fapi/v1/order", {
            "symbol": symbol, "origClientOrderId": client_id, "orderId": order_id}, signed=True)

    async def cancel_order(self, symbol, client_id):
        return await self.request("DELETE", "/fapi/v1/order",
                                  {"symbol": symbol, "origClientOrderId": client_id}, signed=True)

    async def open_orders(self):
        return await self.request("GET", "/fapi/v1/openOrders", signed=True)

    async def new_algo(self, **params):
        return await self.request("POST", "/fapi/v1/algoOrder", params, signed=True)

    async def get_algo(self, client_algo_id):
        return await self.request("GET", "/fapi/v1/algoOrder", {"clientAlgoId": client_algo_id}, signed=True)

    async def cancel_algo(self, client_algo_id):
        return await self.request("DELETE", "/fapi/v1/algoOrder", {"clientAlgoId": client_algo_id},
                                  signed=True)

    async def open_algos(self):
        return await self.request("GET", "/fapi/v1/openAlgoOrders", signed=True)

    async def user_trades(self, symbol, start=None, limit=1000):
        return await self.request("GET", "/fapi/v1/userTrades",
                                  {"symbol": symbol, "startTime": start, "limit": limit}, signed=True)

    async def income(self, income_type=None, symbol=None, start=None, limit=1000):
        return await self.request("GET", "/fapi/v1/income", {
            "incomeType": income_type, "symbol": symbol, "startTime": start, "limit": limit}, signed=True)

    # ---- user data stream ----------------------------------------------------------------------
    async def listen_key(self):
        return (await self.request("POST", "/fapi/v1/listenKey", keyed=True))["listenKey"]

    async def keepalive_listen_key(self):
        return await self.request("PUT", "/fapi/v1/listenKey", keyed=True)
