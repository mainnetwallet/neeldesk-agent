"""LIVE: the same Executor interface over the Binance REST API. The exchange is the source of truth."""
from __future__ import annotations

import logging
from decimal import Decimal

from ..config import Settings
from ..net.rest import BinanceClient, BinanceError
from ..util import D, fmt, now_ms
from .base import (Account, Bracket, Executor, Fill, OpenOrder, OrderRejected, OrderResult, Position,
                   SymbolRules)

log = logging.getLogger(__name__)
NOT_FOUND = {-2013, -2011}
ALGO_STATUS = {"NEW": "NEW", "TRIGGERING": "NEW", "TRIGGERED": "FILLED", "FINISHED": "FILLED",
               "CANCELED": "CANCELED", "EXPIRED": "EXPIRED", "REJECTED": "REJECTED"}


def _result(cid: str, o: dict) -> OrderResult:
    return OrderResult(cid, o.get("status", "NEW"), D(o.get("executedQty", "0")), D(o.get("avgPrice", "0") or "0"))


class LiveExecutor(Executor):
    book = "LIVE"

    def __init__(self, client: BinanceClient, settings: Settings):
        self.client, self.s = client, settings
        self._rules: dict[str, tuple[int, SymbolRules]] = {}
        self._order_cids: dict[tuple[str, int], str] = {}
        self._asset_price: dict[str, Decimal] = {}

    async def account(self) -> Account:
        a = await self.client.account()
        return Account(D(a["totalWalletBalance"]), D(a["totalMarginBalance"]), D(a["availableBalance"]),
                       D(a["totalUnrealizedProfit"]))

    async def positions(self) -> dict[str, Position]:
        out = {}
        for p in await self.client.positions():
            qty = D(p["positionAmt"])
            if qty:
                out[p["symbol"]] = Position(p["symbol"], qty, D(p["entryPrice"]), D(p["markPrice"]),
                                            D(p["unRealizedProfit"]), D(p["liquidationPrice"]),
                                            D(p.get("isolatedMargin", p.get("isolatedWallet", "0"))))
        return out

    async def open_orders(self) -> list[OpenOrder]:
        out = [OpenOrder(o["symbol"], o["clientOrderId"], False, o["type"], o["side"], D(o["origQty"]),
                         D(o["price"]), o["status"]) for o in await self.client.open_orders()]
        for o in await self.client.open_algos():
            out.append(OpenOrder(o["symbol"], o["clientAlgoId"], True, o.get("orderType", o.get("type", "")),
                                 o["side"], D(o.get("quantity", "0")), D(o.get("triggerPrice", "0")), "NEW"))
        return out

    async def rules(self, symbol: str) -> SymbolRules:
        cached = self._rules.get(symbol)
        if cached and now_ms() - cached[0] < 3_600_000:
            return cached[1]
        data = await self.client.leverage_brackets(symbol)
        entry = data[0] if isinstance(data, list) else data
        brackets = [Bracket(D(b["notionalCap"]), int(b["initialLeverage"]), D(b["maintMarginRatio"]), D(b["cum"]))
                    for b in sorted(entry["brackets"], key=lambda b: D(b["notionalCap"]))]
        fee = await self.client.commission_rate(symbol)
        rules = SymbolRules(brackets, D(fee["takerCommissionRate"]), D(fee["makerCommissionRate"]))
        self._rules[symbol] = (now_ms(), rules)
        return rules

    async def prepare(self, symbol: str, leverage: int) -> None:
        await self.client.set_isolated(symbol)
        await self.client.set_leverage(symbol, leverage)

    async def order(self, symbol, side, qty, cid, *, limit=None, reduce_only=False) -> OrderResult:
        params = dict(symbol=symbol, side=side, quantity=fmt(qty), newClientOrderId=cid,
                      newOrderRespType="RESULT", type="LIMIT" if limit is not None else "MARKET")
        if limit is not None:
            params.update(price=fmt(limit), timeInForce="IOC")
        if reduce_only:
            params["reduceOnly"] = "true"
        try:
            o = await self.client.new_order(**params)
        except BinanceError as exc:
            raise OrderRejected(f"{exc.code} {exc.msg}") from None
        if o.get("orderId"):
            self._order_cids[(symbol, int(o["orderId"]))] = cid
        return _result(cid, o)

    async def place_trigger(self, symbol, side, qty, trigger, cid, kind) -> OrderResult:
        try:
            await self.client.new_algo(
                algoType="CONDITIONAL", symbol=symbol, side=side, type=kind, quantity=fmt(qty),
                triggerPrice=fmt(trigger), workingType=self.s.stop_working_type, reduceOnly="true",
                clientAlgoId=cid)
        except BinanceError as exc:
            existing = await self.get_order(symbol, cid, True)
            if existing and existing.status == "NEW":
                return existing
            raise OrderRejected(f"{exc.code} {exc.msg}", would_trigger=exc.code == -2021) from None
        return OrderResult(cid, "NEW")

    async def get_order(self, symbol, cid, algo=False) -> OrderResult | None:
        try:
            if algo:
                o = await self.client.get_algo(cid)
                return OrderResult(cid, ALGO_STATUS.get(o.get("algoStatus", ""), o.get("algoStatus", "")),
                                   D(o.get("actualQty") or "0"), D(o.get("actualPrice") or "0"))
            o = await self.client.get_order(symbol, client_id=cid)
        except BinanceError as exc:
            if exc.code in NOT_FOUND:
                return None
            raise
        if o.get("orderId"):
            self._order_cids[(symbol, int(o["orderId"]))] = cid
        return _result(cid, o)

    async def cancel(self, symbol, cid, algo=False) -> None:
        try:
            if algo:
                await self.client.cancel_algo(cid)
            else:
                await self.client.cancel_order(symbol, cid)
        except BinanceError as exc:
            if exc.code not in NOT_FOUND:
                raise

    async def _client_id_for(self, symbol: str, order_id: int) -> str | None:
        key = (symbol, order_id)
        if key not in self._order_cids:
            try:
                o = await self.client.get_order(symbol, order_id=order_id)
                self._order_cids[key] = o.get("clientOrderId", "")
            except BinanceError as exc:
                if exc.code not in NOT_FOUND:
                    raise
                self._order_cids[key] = ""
        return self._order_cids[key] or None

    async def _usdt(self, amount: Decimal, asset: str) -> Decimal:
        """Commission may be paid in BNB (discount); convert at the current mark price."""
        if asset == "USDT" or not amount:
            return amount
        if asset not in self._asset_price:
            self._asset_price[asset] = D((await self.client.premium_index(f"{asset}USDT"))["markPrice"])
        return amount * self._asset_price[asset]

    async def fills(self, symbol: str, since_ms: int) -> list[Fill]:
        out = []
        for t in await self.client.user_trades(symbol, start=max(0, since_ms)):
            fee = await self._usdt(D(t.get("commission", "0")), t.get("commissionAsset", "USDT"))
            out.append(Fill(str(t["id"]), symbol, t["side"], D(t["qty"]), D(t["price"]), fee, int(t["time"]),
                            await self._client_id_for(symbol, int(t["orderId"]))))
        return sorted(out, key=lambda f: (f.ts, f.fill_id))

    async def funding_paid(self, symbol: str, since_ms: int) -> Decimal:
        rows = await self.client.income("FUNDING_FEE", symbol, since_ms)
        return -sum((D(r["income"]) for r in rows), Decimal(0))
