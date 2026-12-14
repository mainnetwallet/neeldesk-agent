"""The context package: timestamped, labelled blocks, each with its data quality."""
from __future__ import annotations

from decimal import Decimal

from ..config import Settings
from ..market import chart
from ..market import indicators as ind
from ..market import regime as rg
from ..market.data import MarketData
from ..stats import trade_stats
from ..util import D, TF_MS, iso, now_ms

CANDLE_COUNTS = {"1m": 30, "5m": 30, "15m": 48, "1h": 48, "4h": 36, "1d": 30}


def block(data, as_of: int | None, max_age_ms: int | None = None) -> dict:
    if data in (None, {}, []):
        quality = "MISSING"
    elif as_of and max_age_ms and now_ms() - as_of > max_age_ms:
        quality = "STALE"
    else:
        quality = "OK"
    return {"as_of": iso(as_of) if as_of else None, "quality": quality, "data": data}


def correlation(a: list[float], b: list[float]) -> float | None:
    n = min(len(a), len(b))
    if n < 20:
        return None
    a, b = a[-n:], b[-n:]
    ma, mb = sum(a) / n, sum(b) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    va, vb = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
    return round(cov / (va * vb) ** 0.5, 3) if va and vb else None


def returns(market: MarketData, symbol: str) -> list[float]:
    series = market.closed(symbol, "1h")[-100:]
    return [b.close / a.close - 1 for a, b in zip(series, series[1:])]


def market_blocks(market: MarketData, symbol: str, s: Settings) -> dict:
    now = now_ms()
    out = {}
    for tf, count in CANDLE_COUNTS.items():
        series = market.closed(symbol, tf)
        rows = [[iso(c.open_time)[:16], c.open, c.high, c.low, c.close, round(c.volume, 3)] for c in series[-count:]]
        last = series[-1].close_time if series else None
        out[f"ohlcv_{tf}"] = block(rows, last, 2 * TF_MS[tf])
        if tf in ("15m", "1h", "4h", "1d"):
            out[f"indicators_{tf}"] = block(ind.summary(series), last, 2 * TF_MS[tf])
    out["regime"] = block({tf: rg.classify(market.closed(symbol, tf)[-200:], s.shock_atr_mult) for tf in ("4h", "1h")}, now)
    book = market.books.get(symbol)
    if book and book.bids and book.asks:
        bids, asks = book.bids[:10], book.asks[:10]
        bid_qty, ask_qty = sum(q for _, q in bids), sum(q for _, q in asks)
        out["order_book"] = block({
            "bids": [[str(p), str(q)] for p, q in bids], "asks": [[str(p), str(q)] for p, q in asks],
            "spread_bps": round(float(book.spread_bps), 3),
            "imbalance": round(float((bid_qty - ask_qty) / (bid_qty + ask_qty)), 3)}, book.ts, 10_000)
    else:
        out["order_book"] = block(None, None)
    tape = list(market.tape.get(symbol, []))
    flow = None
    if tape:
        buy = sum((D(t["qty"]) for t in tape if t["side"] == "BUY"), Decimal(0))
        sell = sum((D(t["qty"]) for t in tape if t["side"] == "SELL"), Decimal(0))
        flow = {"trades": len(tape), "since": iso(tape[0]["ts"]), "aggressive_buy_qty": str(buy),
                "aggressive_sell_qty": str(sell)}
    out["aggressive_flow"] = block(flow, tape[-1]["ts"] if tape else None, 60_000)
    liq = list(market.liquidations.get(symbol, []))[-20:]
    out["liquidations"] = {"as_of": iso(now), "quality": "OK", "data": liq}
    funding = market.funding.get(symbol)
    mark = market.mark(symbol)
    index = market.index.get(symbol)
    oi = market.open_interest.get(symbol, [])
    out["derivatives"] = block({
        "funding_rate": funding["rate"] if funding else None,
        "next_funding": iso(funding["next_time"]) if funding and funding.get("next_time") else None,
        "open_interest": oi[-1][1] if oi else None,
        "open_interest_change_24h_pct": round((oi[-1][1] / oi[0][1] - 1) * 100, 3) if len(oi) > 1 and oi[0][1] else None,
        "long_short_ratio": market.long_short.get(symbol),
        "mark": str(mark) if mark else None, "index": str(index) if index else None,
        "basis_bps": round(float((mark - index) / index * 10_000), 3) if mark and index else None,
    } if funding else None, oi[-1][0] if oi else now)
    majors = {}
    mine = returns(market, symbol)
    for major in ("BTCUSDT", "ETHUSDT"):
        series = market.closed(major, "1h")
        if series:
            majors[major] = {"close": series[-1].close,
                             "change_24h_pct": round((series[-1].close / series[-min(25, len(series))].close - 1) * 100, 3),
                             "regime_1h": rg.classify(series[-200:], s.shock_atr_mult),
                             "correlation_1h": correlation(mine, returns(market, major))}
    out["majors"] = block(majors, now)
    return out


def charts(market: MarketData, symbol: str) -> list[bytes]:
    return [chart.render(market.closed(symbol, tf)) for tf in ("15m", "1h", "4h") if market.closed(symbol, tf)]


async def account_block(engine, symbol: str, market: MarketData, s: Settings) -> dict:
    """One book's balance, positions, orders, exposure and minimum order sizes."""
    info = market.symbols.get(symbol)
    price = market.mark(symbol)
    try:
        account = await engine.ex.account()
        positions = await engine.ex.positions()
        orders = await engine.ex.open_orders()
        rules = await engine.ex.rules(symbol)
    except Exception as exc:
        return block(None, None) | {"error": type(exc).__name__}
    available = engine.available(account.available)
    minimum = info.min_order_notional(price) if info and price else None
    max_lev = rules.brackets[0].max_leverage if rules.brackets else 1
    trades = []
    for t in engine.trades.values():
        risk = abs(D(t.entry_avg) - D(t.stop_price)) * D(t.open_qty) if t.state == "OPEN" else None
        trades.append({"trade_id": t.id, "symbol": t.symbol, "state": t.state, "direction": t.direction,
                       "qty": t.open_qty, "entry": t.entry_avg, "stop": t.stop_price,
                       "loss_at_stop_usdt": str(round(risk, 4)) if risk is not None else None,
                       "targets": [{"price": x["price"], "qty": x["qty"], "status": x["status"]} for x in t.tps],
                       "protection": t.protection, "plan_thesis": t.plan.get("thesis", "")})
    exposure = sum((abs(p.qty) * p.mark_price for p in positions.values()), Decimal(0))
    return block({
        "equity_usdt": str(round(account.equity, 6)), "available_margin_usdt": str(round(max(available, Decimal(0)), 6)),
        "positions": [{"symbol": p.symbol, "qty": str(p.qty), "entry": str(p.entry_price),
                       "unrealized": str(round(p.unrealized, 6))} for p in positions.values()],
        "plans_and_trades": trades,
        "open_orders": [{"symbol": o.symbol, "type": o.type, "side": o.side, "qty": str(o.qty), "price": str(o.price)}
                        for o in orders],
        "exposure_usdt": str(round(exposure, 4)),
        "fees": {"taker": str(rules.taker), "maker": str(rules.maker), "assumed": rules.assumed},
        "max_leverage_first_bracket": max_lev,
        "min_order_notional": str(round(minimum, 4)) if minimum else None,
        "min_margin_by_leverage": {str(n): str(round(minimum / n, 4)) for n in (1, 3, 5, 10, 20) if n <= max_lev}
        if minimum else None,
    }, now_ms())


async def setup_statistics(store, symbol: str, regime: str) -> dict:
    out = {}
    for name, coll in (("ai_book", "trades"), ("code_only", "shadow_trades")):
        rows = await store.find(coll, {"symbol": symbol}, limit=500)
        rows = [r for r in rows if coll == "shadow_trades" or r["state"] in ("CLOSED", "REVIEWED")]
        setups = sorted({r["setup"] for r in rows})
        out[name] = {sname: {k: v for k, v in trade_stats([r for r in rows if r["setup"] == sname]).items()
                             if k in ("trades", "net", "win_rate", "expectancy_r")} for sname in setups}
    out["regime_now"] = regime
    return out
