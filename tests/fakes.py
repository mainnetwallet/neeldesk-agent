"""Test doubles: a synthetic market and an in-process fake of the Binance USD-M signed API.

Nothing here talks to a network. All prices are made up and used only by tests.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal
from urllib.parse import parse_qs

import httpx

from neeldesk.config import Settings
from neeldesk.domain import Candle, SymbolInfo, TradePlan
from neeldesk.market.data import MarketData
from neeldesk.util import D, TF_MS, iso, now_ms

from neeldesk.ops.synthetic import SYM, candles, make_market, plan, set_price, symbol_info  # noqa: E402,F401


def settings(**kw) -> Settings:
    base = dict(neeldesk_env="demo", binance_api_key="test-key-123456", binance_api_secret="test-secret-123456",
                allow_live=True, paper_latency_ms=0, retry_delay_s=0, paper_start_balance=D("1000"),
                data_max_age_s=30)
    base.update(kw)
    return Settings(**base)


class FakeBinance:
    """Enough of /fapi for LiveExecutor, with failure injection."""

    def __init__(self, market: MarketData, wallet="1000"):
        self.market = market
        self.wallet = D(wallet)
        self.pos: dict[str, list[Decimal]] = {}  # symbol -> [qty, entry]
        self.orders: dict[str, dict] = {}
        self.algos: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []
        self.fail: dict[str, list] = {}  # "POST /fapi/v1/order" -> queued failures
        self.next_id = 1
        self.fill_cap: Decimal | None = None
        self.restrictions = {"enableWithdrawals": False, "enableFutures": True, "ipRestrict": True,
                             "enableReading": True}
        self.hedge_mode = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def inject(self, route: str, *failures) -> None:
        self.fail.setdefault(route, []).extend(failures)

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def _fill(self, symbol, side, qty, price, order_id, client_id):
        sign = 1 if side == "BUY" else -1
        held, entry = self.pos.get(symbol, [D(0), D(0)])
        fee = price * qty * D("0.0005")
        realized = D(0)
        if held * sign < 0:
            closing = min(qty, abs(held))
            realized = (price - entry) * closing * (1 if held > 0 else -1)
        new = held + sign * qty
        if held * sign >= 0:
            entry = (entry * abs(held) + price * qty) / (abs(held) + qty)
        self.wallet += realized - fee
        if new:
            self.pos[symbol] = [new, entry]
        else:
            self.pos.pop(symbol, None)
        self.trades.append({"id": self._id(), "orderId": order_id, "symbol": symbol, "side": side,
                            "qty": str(qty), "price": str(price), "commission": str(fee),
                            "commissionAsset": "USDT", "time": now_ms(), "realizedPnl": str(realized)})

    def _execute(self, p: dict) -> dict:
        symbol, side, qty = p["symbol"], p["side"], D(p["quantity"])
        book = self.market.books[symbol]
        price = book.best_ask if side == "BUY" else book.best_bid
        held = self.pos.get(symbol, [D(0)])[0]
        if p.get("reduceOnly") == "true":
            if held == 0 or (held > 0) == (side == "BUY"):
                raise ApiError(-2022, "ReduceOnly Order is rejected.")
            qty = min(qty, abs(held))
        filled = qty
        if p.get("type") == "LIMIT":
            limit = D(p["price"])
            if (side == "BUY" and price > limit) or (side == "SELL" and price < limit):
                filled = D(0)
        if self.fill_cap is not None:
            filled = min(filled, self.fill_cap)
        oid = self._id()
        cid = p["newClientOrderId"]
        if filled:
            self._fill(symbol, side, filled, price, oid, cid)
        order = {"orderId": oid, "clientOrderId": cid, "symbol": symbol, "side": side, "type": p["type"],
                 "status": "FILLED" if filled == qty else "EXPIRED", "executedQty": str(filled),
                 "avgPrice": str(price if filled else 0), "origQty": str(qty), "price": p.get("price", "0")}
        self.orders[cid] = order
        return order

    def on_mark(self, symbol: str) -> None:
        mark = self.market.mark(symbol)
        for cid, a in list(self.algos.items()):
            if a["symbol"] != symbol or a["algoStatus"] != "NEW":
                continue
            trigger = D(a["triggerPrice"])
            falling = (a["side"] == "SELL") == (a["orderType"] == "STOP_MARKET")
            if (mark <= trigger) if falling else (mark >= trigger):
                a["algoStatus"] = "FINISHED"
                try:
                    self._execute({"symbol": symbol, "side": a["side"], "quantity": a["quantity"],
                                   "reduceOnly": "true", "type": "MARKET", "newClientOrderId": cid})
                except ApiError:
                    a["algoStatus"] = "EXPIRED"

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        route = f"{request.method} {path}"
        p = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        self.requests.append((request.method, path, p))
        queued = self.fail.get(route)
        if queued:
            failure = queued.pop(0)
            if failure == "timeout":
                raise httpx.ReadTimeout("injected")
            if failure == "timeout_after":  # executes, but the answer is lost
                self._route(request.method, path, p)
                raise httpx.ReadTimeout("injected")
            if failure != "ok":
                status, code, msg = failure
                return httpx.Response(status, json={"code": code, "msg": msg}, headers={"retry-after": "1"})
        try:
            return httpx.Response(200, content=json.dumps(self._route(request.method, path, p)))
        except ApiError as exc:
            return httpx.Response(400, json={"code": exc.code, "msg": exc.msg})

    def _public(self, path, p):
        """Public market-data routes, served from the synthetic market."""
        m = self.market
        if path == "/fapi/v1/exchangeInfo":
            return {"symbols": [{
                "symbol": i.symbol, "status": i.status, "contractType": i.contract_type, "quoteAsset": i.quote,
                "onboardDate": i.onboard_date, "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": str(i.tick)},
                    {"filterType": "LOT_SIZE", "stepSize": str(i.step), "minQty": str(i.min_qty), "maxQty": str(i.max_qty)},
                    {"filterType": "MARKET_LOT_SIZE", "stepSize": str(i.market_step), "minQty": str(i.market_min_qty),
                     "maxQty": str(i.market_max_qty)},
                    {"filterType": "MIN_NOTIONAL", "notional": str(i.min_notional)},
                    {"filterType": "PERCENT_PRICE", "multiplierUp": str(i.percent_up), "multiplierDown": str(i.percent_down)}]}
                for i in m.symbols.values()]}
        if path == "/fapi/v1/klines":
            rows = m.candles.get((p["symbol"], p["interval"]), [])[-int(p.get("limit", 500)):]
            return [[c.open_time, str(c.open), str(c.high), str(c.low), str(c.close), str(c.volume), c.close_time,
                     "0", 0, "0", str(c.taker_buy), "0"] for c in rows]
        if path == "/fapi/v1/ticker/24hr":
            out = []
            for sym in m.symbols:
                px = m.last(sym)
                out.append({"symbol": sym, "lastPrice": str(px), "quoteVolume": "900000000", "highPrice": str(px * D("1.03")),
                            "lowPrice": str(px * D("0.97")), "priceChangePercent": "1.5"})
            return out
        if path == "/fapi/v1/ticker/bookTicker":
            return [{"symbol": sym, "bidPrice": str(b.best_bid), "askPrice": str(b.best_ask)}
                    for sym, b in m.books.items()]
        if path == "/fapi/v1/depth":
            b = m.books[p["symbol"]]
            return {"bids": [[str(a), str(q)] for a, q in b.bids], "asks": [[str(a), str(q)] for a, q in b.asks]}
        if path == "/fapi/v1/premiumIndex":
            px = m.mark(p["symbol"])
            f = m.funding.get(p["symbol"], {"rate": "0.0001", "next_time": now_ms() + 3_600_000})
            return {"markPrice": str(px), "indexPrice": str(px), "lastFundingRate": f["rate"],
                    "nextFundingTime": f["next_time"]}
        if path == "/futures/data/openInterestHist":
            return [{"timestamp": now_ms() - i * 3_600_000, "sumOpenInterest": "1000"} for i in range(30, 0, -1)]
        if path == "/futures/data/globalLongShortAccountRatio":
            return [{"longShortRatio": "1.1", "timestamp": now_ms()}]
        if path == "/fapi/v1/fundingRate":
            return []
        if path == "/sapi/v1/account/apiRestrictions":
            return self.restrictions
        raise KeyError(path)

    def _route(self, method, path, p):
        try:
            return self._public(path, p)
        except KeyError:
            pass
        if path == "/fapi/v1/time":
            return {"serverTime": now_ms()}
        if path == "/fapi/v3/account":
            unreal = sum(((self.market.mark(s) - e) * q for s, (q, e) in self.pos.items()), D(0))
            locked = sum((abs(q) * e / 5 for q, e in self.pos.values()), D(0))
            return {"totalWalletBalance": str(self.wallet), "totalMarginBalance": str(self.wallet + unreal),
                    "availableBalance": str(self.wallet - locked), "totalUnrealizedProfit": str(unreal)}
        if path == "/fapi/v3/positionRisk":
            return [{"symbol": s, "positionAmt": str(q), "entryPrice": str(e), "markPrice": str(self.market.mark(s)),
                     "unRealizedProfit": str((self.market.mark(s) - e) * q), "liquidationPrice": "0",
                     "isolatedMargin": "1"} for s, (q, e) in self.pos.items()]
        if path == "/fapi/v1/leverageBracket":
            return [{"symbol": p.get("symbol", SYM), "brackets": [
                {"notionalCap": 1_000_000, "initialLeverage": 20, "maintMarginRatio": 0.01, "cum": 0}]}]
        if path == "/fapi/v1/commissionRate":
            return {"takerCommissionRate": "0.0005", "makerCommissionRate": "0.0002"}
        if path in ("/fapi/v1/leverage", "/fapi/v1/marginType"):
            return {}
        if path == "/fapi/v1/positionSide/dual":
            return {"dualSidePosition": self.hedge_mode}
        if path == "/fapi/v1/order":
            if method == "POST":
                if p["newClientOrderId"] in self.orders:
                    raise ApiError(-4116, "ClientOrderId is duplicated.")
                return self._execute(p)
            found = self.orders.get(p.get("origClientOrderId")) or next(
                (o for o in self.orders.values() if str(o["orderId"]) == p.get("orderId")), None)
            if not found:
                raise ApiError(-2013, "Order does not exist.")
            return found
        if path == "/fapi/v1/openOrders":
            return [o for o in self.orders.values() if o["status"] == "NEW"]
        if path == "/fapi/v1/algoOrder":
            cid = p["clientAlgoId"]
            if method == "POST":
                assert p["algoType"] == "CONDITIONAL" and "triggerPrice" in p and "stopPrice" not in p
                if cid in self.algos:
                    raise ApiError(-4116, "ClientOrderId is duplicated.")
                mark, trigger = self.market.mark(p["symbol"]), D(p["triggerPrice"])
                falling = (p["side"] == "SELL") == (p["type"] == "STOP_MARKET")
                if (mark <= trigger) if falling else (mark >= trigger):
                    raise ApiError(-2021, "Order would immediately trigger.")
                self.algos[cid] = {"algoId": self._id(), "clientAlgoId": cid, "symbol": p["symbol"],
                                   "side": p["side"], "orderType": p["type"], "quantity": p["quantity"],
                                   "triggerPrice": p["triggerPrice"], "algoStatus": "NEW",
                                   "workingType": p["workingType"]}
                return self.algos[cid]
            algo = self.algos.get(cid)
            if not algo:
                raise ApiError(-2013, "Order does not exist.")
            if method == "DELETE":
                if algo["algoStatus"] != "NEW":
                    raise ApiError(-2011, "Unknown order sent.")
                algo["algoStatus"] = "CANCELED"
            return algo
        if path == "/fapi/v1/openAlgoOrders":
            return [a for a in self.algos.values() if a["algoStatus"] == "NEW"]
        if path == "/fapi/v1/userTrades":
            return [t for t in self.trades if t["symbol"] == p["symbol"] and t["time"] >= int(p.get("startTime", 0))]
        if path == "/fapi/v1/income":
            return []
        raise ApiError(-1, f"fake has no route {method} {path}")


class ApiError(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg
