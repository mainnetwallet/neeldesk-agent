"""Code-only shadow book: the benchmark rules run on live data, without any AI."""
from __future__ import annotations

from ..config import Settings
from ..domain import Candle
from ..market import indicators as ind
from ..market import regime as rg
from ..market.data import MarketData
from ..util import D, day_start_ms, now_ms, short_hash
from .signals import SetupInput, detect
from .sim import BenchmarkSim, S0Book


def setup_input(market: MarketData, symbol: str) -> SetupInput:
    funding = market.funding.get(symbol)
    return SetupInput(symbol, market.closed(symbol, "15m")[-200:], market.closed(symbol, "1h")[-200:],
                      market.closed(symbol, "4h")[-200:],
                      float(funding["rate"]) if funding else None,
                      [v for _, v in market.open_interest.get(symbol, [])])


class ShadowBook:
    def __init__(self, store, market: MarketData, settings: Settings):
        self.store, self.market, self.s = store, market, settings
        self.sim = BenchmarkSim(float(settings.benchmark_balance), float(settings.default_taker_fee))
        self.s0 = S0Book(self.sim, settings.lookbacks)
        self.signals: list[dict] = []
        self.s0_days: dict[str, int] = {}
        self._funded: dict[str, int] = {}

    async def load(self) -> None:
        doc = await self.store.get("kv", "shadow")
        if doc:
            self.sim.load(doc["sim"])
            self.s0.load(doc["s0"])
            self.signals, self.s0_days = doc["signals"], doc["s0_days"]

    async def save(self) -> None:
        for trade in self.sim.closed:
            key = short_hash(f"{trade['setup']}{trade['symbol']}{trade['entry_ts']}{trade.get('lookback', '')}", 16)
            await self.store.put("shadow_trades", key, {**trade, "regime": trade.get("regime", "")},
                                 ts=trade["exit_ts"])
        self.sim.closed.clear()
        await self.store.put("kv", "shadow", {"sim": self.sim.state(), "s0": self.s0.state(),
                                              "signals": self.signals[-500:], "s0_days": self.s0_days})

    def _record(self, setup: str, symbol: str, direction: str, ts: int) -> None:
        self.signals.append({"setup": setup, "symbol": symbol, "direction": direction, "ts": ts})
        self.signals = self.signals[-500:]

    def signals_today(self) -> dict[str, int]:
        start = day_start_ms(now_ms())
        out: dict[str, int] = {}
        for s in self.signals:
            if s["ts"] >= start:
                out[s["setup"]] = out.get(s["setup"], 0) + 1
        return out

    async def on_candle(self, symbol: str, tf: str, candle: Candle) -> list:
        """Returns the S1-S4 signals detected on a 15m close (they also feed the AI meeting)."""
        if tf == "1d":
            before = self.s0.target_share(symbol)
            self.s0.on_daily_close(symbol, self.market.closed(symbol, "1d"))
            self.s0_days[symbol] = candle.close_time
            if any(o[0] == "enter" for o in self.s0.pending.get(symbol, [])) and before == 0:
                self._record("S0", symbol, "LONG", candle.close_time)
            await self.save()
            return []
        if tf != "15m":
            return []
        if symbol in self.s0.pending and candle.open_time > self.s0_days.get(symbol, 0):
            self.s0.on_daily_open(symbol, candle)
        series = self.market.closed(symbol, "15m")
        atr = ind.atr(series[-100:])[-1] if len(series) > 15 else None
        self._apply_funding(symbol, candle)
        self.sim.on_bar(symbol, candle, atr)
        x = setup_input(self.market, symbol)
        found = detect(x, {"shock_atr_mult": self.s.shock_atr_mult, "s4_funding": self.s.funding_extreme})
        for signal in found:
            self._record(signal.setup, symbol, signal.direction, signal.ts)
        for signal in found:
            if self.sim.submit(signal):
                break
        await self.save()
        return found

    def _apply_funding(self, symbol: str, candle: Candle) -> None:
        info = self.market.funding.get(symbol)
        if not info or not info.get("next_time"):
            return
        due = self._funded.get(symbol)
        if due and candle.open_time <= due <= candle.close_time + 1:
            self.sim.on_funding(symbol, float(info["rate"]), candle.close)
            self.s0.on_funding(symbol, float(info["rate"]), candle.close)
        self._funded[symbol] = info["next_time"]

    def regime(self, symbol: str, tf: str = "1h") -> str:
        return rg.classify(self.market.closed(symbol, tf)[-200:], self.s.shock_atr_mult)

    async def open_positions(self) -> list[dict]:
        rows = [{"setup": p["setup"], "symbol": s, "direction": p["direction"], "entry": p["entry"],
                 "stop": p["stop"]} for s, p in self.sim.positions.items()]
        rows += [{"setup": "S0", "symbol": s, "direction": "LONG", "share": round(len(legs) / len(self.s.lookbacks), 3)}
                 for s, legs in self.s0.legs.items() if legs]
        return rows


__all__ = ["ShadowBook", "setup_input", "D"]
