"""Read models for the dashboard. Money is a string; every figure is net of fees and funding unless it says otherwise."""
from __future__ import annotations

from decimal import Decimal

from ..domain import ARMED, CLOSED, LIVE, OPEN, PAPER, REVIEWED
from ..stats import MIN_SAMPLE, grouped, trade_stats
from ..util import D, day_start_ms, now_ms

SETUPS = ["S0", "S1", "S2", "S3", "S4"]
BASIS = "net of fees and funding"


async def cached(app, key: str, ttl: float, factory):
    """Tiny TTL cache so a 1 Hz push does not hammer the database."""
    import time
    cache = app.__dict__.setdefault("_view_cache", {})
    hit = cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    value = await factory()
    cache[key] = (time.monotonic(), value)
    return value


def s(x) -> str:
    return format(D(x), "f")


def unrealized(t, mark: Decimal | None) -> Decimal:
    if mark is None or D(t.open_qty) <= 0:
        return Decimal(0)
    return (mark - D(t.entry_avg)) * D(t.open_qty) * t.sign


def position_row(t, market, equity: Decimal) -> dict:
    mark = market.mark(t.symbol)
    qty, entry = D(t.open_qty), D(t.entry_avg)
    upnl = unrealized(t, mark)
    margin = D(t.margin) or Decimal(1)
    notional = (mark or entry) * qty
    open_fees = D(t.fees)
    return {
        "id": t.id, "symbol": t.symbol, "direction": t.direction, "setup": t.setup, "state": t.state,
        "protection": t.protection, "qty": s(qty), "entry": s(entry), "mark": s(mark) if mark else None,
        "stop": t.stop_price, "targets": [{"price": tp["price"], "qty": tp["qty"], "status": tp.get("status", "")}
                                          for tp in t.tps] or [{"price": p, "qty": q, "status": "PLANNED"}
                                                               for p, q in t.planned_tps],
        "upnl": s(upnl), "realized": t.realized, "fees": s(open_fees), "funding": t.funding,
        "return_pct": float(upnl / margin * 100), "notional": s(notional),
        "exposure_pct": float(notional / equity * 100) if equity else 0.0, "leverage": t.leverage,
        "opened_ms": t.opened_ms, "bars": t.bars,
        "recent_fills": [{"ts": f["ts"], "side": f["side"], "qty": f["qty"], "price": f["price"]}
                         for f in t.fills[-3:]],
    }


def armed_row(t) -> dict:
    plan = t.plan
    return {"id": t.id, "symbol": t.symbol, "direction": t.direction, "setup": t.setup, "state": t.state,
            "zone": plan.get("zone"), "created_ms": t.created_ms, "reason": t.reason, "note": t.note,
            "expires_ms": plan.get("expires_ms")}


async def equity_history(store, book: str, since: int, limit: int = 2000) -> list[list]:
    rows = await store.find("equity", {"book": book}, since=since, limit=limit, newest_first=False)
    return [[r["ts"], r["equity"]] for r in rows]


def drawdown(points: list[list]) -> tuple[float, float]:
    peak, worst, cur = 0.0, 0.0, 0.0
    for _, eq in points:
        eq = float(eq)
        peak = max(peak, eq)
        cur = (peak - eq) / peak * 100 if peak else 0.0
        worst = max(worst, cur)
    return cur, worst


async def closed_trades(store, book: str, limit: int = 2000) -> list[dict]:
    rows = await store.find("trades", {"book": book}, limit=limit)
    return [r for r in rows if r["state"] in (CLOSED, REVIEWED) and r.get("opened_ms")]


def session_stats(trades: list[dict], since: int) -> dict:
    today = [t for t in trades if t["closed_ms"] >= since]
    st = trade_stats(today)
    pf = st["profit_factor"]
    return {"trades": st["trades"], "net": s(sum(D(t["net"]) for t in today)),
            "win_rate": st["win_rate"], "profit_factor": pf, "min_sample": MIN_SAMPLE}


async def book_state(app, book: str) -> dict:
    engine = app.desk.engines.get(book)
    if not engine:
        return {"book": book, "available": False}
    try:
        account = await engine.ex.account()
        ok, err = True, ""
    except Exception as exc:
        account, ok, err = None, False, f"{type(exc).__name__}: {exc}"
    day = day_start_ms(now_ms())
    equity = account.equity if account else Decimal(0)
    curve = await equity_history(app.store, book, day - 7 * 86_400_000)
    cur_dd, max_dd = drawdown(curve)
    opens = [position_row(t, app.market, equity) for t in engine.trades.values() if t.state == OPEN]
    done = await cached(app, f"closed:{book}", 5, lambda: closed_trades(app.store, book, 500))
    closed_today = [t for t in done if t["closed_ms"] >= day]
    upnl = sum((D(p["upnl"]) for p in opens), Decimal(0))
    day_net = sum((D(t["net"]) for t in closed_today), Decimal(0)) + upnl
    out = {
        "book": book, "available": True, "account_ok": ok, "error": err, "basis": BASIS,
        "equity": s(equity), "wallet": s(account.wallet) if account else None,
        "available_balance": s(account.available) if account else None,
        "unrealized": s(upnl), "realized_today": s(sum((D(t["net"]) for t in closed_today), Decimal(0))),
        "day_pnl": s(day_net), "drawdown_pct": cur_dd, "max_drawdown_pct": max_dd,
        "curve": curve[-300:], "positions": opens,
        "armed": [armed_row(t) for t in engine.trades.values() if t.state == ARMED],
        "exposure_pct": sum(p["exposure_pct"] for p in opens),
        "totals": {"upnl": s(upnl), "notional": s(sum((D(p["notional"]) for p in opens), Decimal(0)))},
        "session": session_stats(done, day), "all_protected": engine.all_protected(),
        "foreign": sorted(engine.foreign), "foreign_instance": engine.foreign_instance,
        "reconciled": app.desk.reconciled.get(book, False),
    }
    if book == PAPER:
        out["fill_model"] = {"latency_ms": app.s.paper_latency_ms, "pessimistic_slippage_bps":
                             app.s.paper_pessimistic_slippage_bps, "queue_mult": app.s.paper_queue_mult}
        out["session"]["net_pess"] = s(sum((D(t.get("net_pess", 0)) for t in closed_today), Decimal(0)))
        out["session"]["net_opt"] = s(sum((D(t.get("net_opt", 0)) for t in closed_today), Decimal(0)))
    if book == LIVE:
        out["ledger"] = app.live_ledger
    return out


async def strategies(app) -> list[dict]:
    shadow = app.shadow
    trades = await cached(app, "shadow", 10, lambda: app.store.find("shadow_trades", limit=5000, newest_first=False))
    signals = shadow.signals_today()
    rows = []
    for setup in SETUPS:
        mine = [t for t in trades if t["setup"] == setup]
        cum, series = 0.0, []
        for t in mine[-120:]:
            cum += float(t["net"])
            series.append(round(cum, 4))
        if setup == "S0":
            open_n = sum(1 for legs in shadow.s0.legs.values() if legs)
        else:
            open_n = len([p for p in shadow.sim.positions.values() if p["setup"] == setup])
        rows.append({"id": setup, "kind": "BENCHMARK" if setup == "S0" else "SHADOW",
                     "state": f"{open_n} open" if open_n else "flat", "net": s(sum(float(t["net"]) for t in mine)),
                     "series": series, "signals_today": signals.get(setup, 0), "stats": trade_stats(mine)})
    engine = app.desk.engines.get(PAPER)
    ai = list(await cached(app, "closed:PAPER:2000", 10, lambda: closed_trades(app.store, PAPER, 2000)))
    ai.sort(key=lambda t: t["closed_ms"])
    cum, series = Decimal(0), []
    for t in ai[-120:]:
        cum += D(t["net"])
        series.append(float(cum))
    rows.append({"id": "AGENT", "kind": "AI", "state": f"{len(engine.open_trades())} open" if engine else "off",
                 "net": s(sum((D(t["net"]) for t in ai), Decimal(0))), "series": series,
                 "signals_today": len(await cached(app, "meetings:today", 10, lambda: app.store.find(
                     "meetings", since=day_start_ms(now_ms()), limit=500))),
                 "stats": trade_stats(ai)})
    return rows


async def meetings_summary(app, limit: int = 40) -> list[dict]:
    rows = await app.store.find("meetings", limit=limit)
    return [{k: m.get(k) for k in ("decision_id", "ts", "symbol", "setup", "status", "outcome", "books", "votes",
                                   "usage")} | {"turns": len(m.get("transcript", []))} for m in rows]


async def live_meeting(app) -> dict | None:
    """The meeting shown on the desk: one running now, else the latest."""
    rows = await cached(app, "meetings:recent", 2, lambda: app.store.find("meetings", limit=6))
    running = [m for m in rows if m["status"] == "RUNNING"]
    return (running or rows or [None])[0]


async def feed(app, limit: int = 40) -> list[dict]:
    rows = await cached(app, "events", 1, lambda: app.store.find("events", limit=limit))
    return [{k: e.get(k) for k in ("ts", "level", "kind", "book", "symbol", "message")} for e in rows]


def ticker_strip(app) -> list[dict]:
    out, seen = [], set()
    for symbol in ["BTCUSDT", "ETHUSDT", *app.universe[:10], *sorted(app.held_symbols())]:
        if symbol in seen:
            continue
        seen.add(symbol)
        price = app.market.last(symbol)
        t = app.market.ticker.get(symbol, {})
        if price:
            out.append({"symbol": symbol, "price": s(price), "change_pct": float(t.get("priceChangePercent", 0) or 0)})
    return out


def status(app) -> dict:
    d = app.desk
    watched = [x for x in ["BTCUSDT", *app.universe[:5], *sorted(app.held_symbols())] if x in app.market.books]
    ages = [app.market.age_s(x) for x in watched]
    worst = max([a for a in ages if a != float("inf")] or [None], key=lambda a: a or 0)
    usage = app.llm.usage.to_dict()
    return {
        "ts": now_ms(), "env": app.s.neeldesk_env, "tz": app.s.display_tz, "instance": app.instance_id,
        "feed_connected": app.feed.connected, "feed_age_s": worst, "latency_ms": app.public.last_latency_ms,
        "clock_offset_ms": app.public.time_offset, "user_stream": app.user_stream_ok,
        "banned_until": app.public.banned_until, "used_weight": app.public.used_weight,
        "switches": d.switches, "kill": d.kill, "live_blocker": d.live_blocker(),
        "preflight": {"passed": d.preflight.get("passed"), "ts": d.preflight.get("ts"),
                      "problem": d.preflight_problem(require_fresh=True)},
        "ai": {"configured": app.llm.configured, "usage": usage,
               "model": app.llm.caps.model},
        "allow_live": app.s.allow_live, "has_keys": app.has_keys, "version": app.config_hash[:8],
    }


async def snapshot(app) -> dict:
    books = {b: await book_state(app, b) for b in (PAPER, LIVE)}
    return {"status": status(app), "ticker": ticker_strip(app), "books": books, "strategies": await strategies(app),
            "feed": await feed(app), "meeting": await live_meeting(app), "universe": app.universe[:30]}


def symbol_view(app, symbol: str, tf: str = "15m", limit: int = 300) -> dict:
    m = app.market
    candles = list(m.candles.get((symbol, tf), []))[-limit:]
    forming = m.forming.get((symbol, tf))
    book = m.books.get(symbol)
    from ..market import indicators as ind
    closes = [c.close for c in candles]

    def line(values):
        return [[c.open_time, round(v, 8)] for c, v in zip(candles, values) if v is not None]

    ema20, ema50 = line(ind.ema(closes, 20)), line(ind.ema(closes, 50))
    vwap = line(ind.vwap(candles)) if candles else []
    return {
        "symbol": symbol, "tf": tf,
        "candles": [[c.open_time, float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume)]
                    for c in candles + ([forming] if forming else [])],
        "ema20": ema20, "ema50": ema50, "vwap": vwap,
        "book": {"bids": [[str(p), str(q)] for p, q in (book.bids[:12] if book else [])],
                 "asks": [[str(p), str(q)] for p, q in (book.asks[:12] if book else [])],
                 "spread_bps": float(book.spread_bps) if book and book.spread_bps is not None else None,
                 "age_s": max(0, (now_ms() - book.ts) / 1000) if book else None},
        "regime": app.shadow.regime(symbol), "tape": list(m.tape.get(symbol, []))[-30:], "mark": s(m.mark(symbol)) if m.mark(symbol) else None,
        "funding": m.funding.get(symbol), "tfs": ["1m", "5m", "15m", "1h", "4h", "1d"],
        "markers": [],
    }


def market_view(app, symbol: str) -> dict | None:
    """The fast-moving part for one symbol: order book, tape, mark. Pushed to each client over the WebSocket."""
    m = app.market
    if symbol not in m.symbols:
        return None
    book = m.books.get(symbol)
    return {"symbol": symbol, "mark": s(m.mark(symbol)) if m.mark(symbol) else None,
            "book": {"bids": [[str(p), str(q)] for p, q in (book.bids[:12] if book else [])],
                     "asks": [[str(p), str(q)] for p, q in (book.asks[:12] if book else [])],
                     "spread_bps": float(book.spread_bps) if book and book.spread_bps is not None else None,
                     "age_s": max(0, (now_ms() - book.ts) / 1000) if book else None},
            "tape": list(m.tape.get(symbol, []))[-30:], "funding": m.funding.get(symbol)}


async def markers(app, symbol: str) -> list[dict]:
    out = []
    for book in (PAPER, LIVE):
        for t in await app.store.find("trades", {"book": book, "symbol": symbol}, limit=100):
            if t.get("opened_ms"):
                out.append({"ts": t["opened_ms"], "kind": "entry", "book": book, "direction": t["direction"],
                            "price": t["entry_avg"]})
            if t.get("closed_ms"):
                out.append({"ts": t["closed_ms"], "kind": "exit", "book": book, "direction": t["direction"],
                            "price": t["exit_avg"], "net": t["net"]})
    return sorted(out, key=lambda m: m["ts"])


async def performance(app) -> dict:
    out = {"basis": BASIS, "min_sample": MIN_SAMPLE, "books": {}}
    for book in (PAPER, LIVE):
        trades = await closed_trades(app.store, book, 5000)
        trades.sort(key=lambda t: t["closed_ms"])
        cum, curve = Decimal(0), []
        for t in trades:
            cum += D(t["net"])
            curve.append([t["closed_ms"], s(cum)])
        entry = {"stats": trade_stats(trades), "by_setup": grouped(trades, "setup"),
                 "by_symbol": grouped(trades, "symbol"), "by_direction": grouped(trades, "direction"),
                 "by_reason": grouped(trades, "reason"), "curve": curve[-500:]}
        if book == PAPER:
            entry["pessimistic"] = trade_stats(trades, key_net="net_pess")
            entry["optimistic"] = trade_stats(trades, key_net="net_opt")
        out["books"][book] = entry
    out["strategies"] = await strategies(app)
    out["ai_usage_today"] = app.llm.usage.to_dict()
    out["ai_vs_code"] = "AGENT is the AI-driven PAPER book; S0-S4 are code-only shadow books on the same data."
    return out


__all__ = ["snapshot", "symbol_view", "performance"]
