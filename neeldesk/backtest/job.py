"""Download history, build the point-in-time universe and run the walk-forward."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from ..config import Settings, ROOT
from ..net.rest import BinanceClient
from ..util import new_id, now_ms
from .data import History, funding_history, months
from .run import SymbolHistory, walk_forward

log = logging.getLogger(__name__)


def month_of(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m")


def point_in_time_universe(history: History, symbols: list[str], span: list[str], top_n: int) -> dict[str, set[str]]:
    """Members of month M are the top N by quote volume in month M-1 (delisted coins included)."""
    volumes: dict[str, dict[str, float]] = {}
    for symbol in symbols:
        for month in span[:-1]:
            bars = history.klines(symbol, "1d", month)
            if bars:
                volumes.setdefault(month, {})[symbol] = sum(c.volume * c.close for c in bars)
    out = {}
    for previous, month in zip(span, span[1:]):
        ranked = sorted(volumes.get(previous, {}).items(), key=lambda kv: kv[1], reverse=True)
        out[month] = {s for s, _ in ranked[:top_n]}
    return out


async def run_backtest(settings: Settings, store, start: str, end: str, symbols: list[str] | None = None,
                       top_n: int = 10, job_id: str | None = None) -> dict:
    job_id = job_id or new_id("bt")
    record = {"id": job_id, "ts": now_ms(), "status": "RUNNING", "params": {
        "start": start, "end": end, "symbols": symbols, "top_n": top_n}, "result": None, "error": ""}
    await store.put("backtests", job_id, record, ts=record["ts"])
    client = BinanceClient(settings.neeldesk_env, settings.binance_rest_url, settings.binance_api_key,
                           settings.binance_api_secret, read_only=True)
    try:
        history = History(ROOT / "data" / "backtest")
        span = months(start, end)

        def load():
            if symbols:
                universe = {m: set(symbols) for m in span}
                wanted = symbols
            else:
                universe = point_in_time_universe(history, history.all_symbols(), span, top_n)
                wanted = sorted(set().union(*universe.values()))
            bars = {}
            for symbol in wanted:
                series = [c for m in span for c in history.klines(symbol, "15m", m)]
                if series:
                    bars[symbol] = (series, history.open_interest_range(symbol, series[0].open_time,
                                                                        series[-1].close_time))
            return universe, bars

        universe, bars = await asyncio.to_thread(load)
        if not bars:
            raise ValueError("no history found for the requested months and symbols")
        histories = {}
        for symbol, (series, oi) in bars.items():
            funding = await funding_history(client, symbol, series[0].open_time, series[-1].close_time)
            histories[symbol] = SymbolHistory(symbol, series, funding, oi)
        fee, source = float(settings.default_taker_fee), "default taker rate (assumed)"
        if settings.binance_api_key:
            try:
                fee = float((await client.commission_rate(next(iter(histories))))["takerCommissionRate"])
                source = "account taker rate"
            except Exception as exc:
                log.warning("commission rate unavailable: %s", exc)
        result = await asyncio.to_thread(
            walk_forward, histories, lambda ts: universe.get(month_of(ts), set()),
            balance=float(settings.benchmark_balance), fee=fee, lookbacks=settings.lookbacks)
        result["fee_note"] = f"{source}: {fee}"
        record.update(status="DONE", result=result)
    except Exception as exc:
        log.exception("backtest failed")
        record.update(status="FAILED", error=f"{type(exc).__name__}: {exc}")
    finally:
        await client.close()
    await store.put("backtests", job_id, record, ts=record["ts"])
    return record
