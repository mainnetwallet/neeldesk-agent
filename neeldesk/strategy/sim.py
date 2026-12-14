"""Benchmark position simulator shared by the live code-only shadow book and the backtest.

Orders decided on a bar's close fill at the next bar's open, so there is no look-ahead.
If one bar touches both the stop and a target, the stop is taken (conservative).
These rules never constrain the agent's books.
"""
from __future__ import annotations

import math

from ..domain import LONG, SHORT, Candle
from .signals import Signal

RISK_PCT = {"S0": 0.2, "S1": 0.5, "S2": 0.5, "S3": 0.5, "S4": 0.5}


class BenchmarkSim:
    def __init__(self, balance: float, fee_rate: float = 0.0005, slippage_bps: float = 2.0,
                 risk_pct: dict | None = None):
        self.balance = balance
        self.fee_rate, self.slip = fee_rate, slippage_bps / 10_000
        self.risk_pct = risk_pct or RISK_PCT
        self.pending: dict[str, Signal] = {}
        self.positions: dict[str, dict] = {}
        self.closed: list[dict] = []

    # state is JSON-serialisable so the live shadow book survives restarts
    def state(self) -> dict:
        return {"balance": self.balance, "positions": self.positions,
                "pending": {k: v.to_dict() for k, v in self.pending.items()}}

    def load(self, state: dict) -> None:
        self.balance = state["balance"]
        self.positions = state["positions"]
        self.pending = {k: Signal(**{**v, "targets": [tuple(t) for t in v["targets"]]})
                        for k, v in state["pending"].items()}

    def submit(self, signal: Signal) -> bool:
        if signal.symbol in self.positions or signal.symbol in self.pending:
            return False
        self.pending[signal.symbol] = signal
        return True

    def _fill(self, price: float, side_sign: int) -> float:
        return price * (1 + side_sign * self.slip)

    def _open(self, signal: Signal, bar: Candle) -> None:
        sign = 1 if signal.direction == LONG else -1
        entry = self._fill(bar.open, sign)
        risk = (entry - signal.stop) * sign
        if risk <= 0:
            return  # gapped through the stop before entry
        qty = self.balance * self.risk_pct[signal.setup] / 100 / risk
        targets = [list(t) for t in signal.targets if (t[0] - entry) * sign > 0]
        fee = entry * qty * self.fee_rate
        self.positions[signal.symbol] = {
            "setup": signal.setup, "symbol": signal.symbol, "direction": signal.direction,
            "entry": entry, "entry_ts": bar.open_time, "qty": qty, "remaining": qty, "stop": signal.stop,
            "initial_risk": risk * qty, "targets": targets, "trail_atr": signal.trail_atr,
            "breakeven": signal.breakeven, "hit": 0, "best": entry, "realized": 0.0, "fees": fee,
            "funding": 0.0, "balance_at_entry": self.balance, "notional": entry * qty}

    def _close_part(self, pos: dict, qty: float, price: float, ts: int, reason: str) -> None:
        sign = 1 if pos["direction"] == LONG else -1
        qty = min(qty, pos["remaining"])
        fill = self._fill(price, -sign)
        pos["realized"] += (fill - pos["entry"]) * qty * sign
        pos["fees"] += fill * qty * self.fee_rate
        pos["remaining"] -= qty
        if pos["remaining"] <= pos["qty"] * 1e-9:
            net = pos["realized"] - pos["fees"] - pos["funding"]
            self.balance += net
            self.closed.append({
                "setup": pos["setup"], "symbol": pos["symbol"], "direction": pos["direction"],
                "entry_ts": pos["entry_ts"], "exit_ts": ts, "entry": pos["entry"], "exit": fill,
                "net": net, "fees": pos["fees"], "funding": pos["funding"], "reason": reason,
                "r": net / pos["initial_risk"] if pos["initial_risk"] else 0.0,
                "pct": net / pos["balance_at_entry"] * 100, "notional": pos["notional"]})
            del self.positions[pos["symbol"]]

    def on_bar(self, symbol: str, bar: Candle, atr: float | None = None) -> None:
        signal = self.pending.get(symbol)
        if signal and bar.open_time > signal.ts - 1:
            del self.pending[symbol]
            self._open(signal, bar)
        pos = self.positions.get(symbol)
        if not pos or bar.open_time < pos["entry_ts"]:
            return
        sign = 1 if pos["direction"] == LONG else -1
        adverse = bar.low if sign > 0 else bar.high
        favour = bar.high if sign > 0 else bar.low
        if (adverse - pos["stop"]) * sign <= 0:
            gap = min(bar.open, pos["stop"]) if sign > 0 else max(bar.open, pos["stop"])
            self._close_part(pos, pos["remaining"], gap, bar.close_time, "stop")
            return
        while pos["hit"] < len(pos["targets"]):
            price, pct = pos["targets"][pos["hit"]]
            if (favour - price) * sign < 0:
                break
            last = pos["hit"] == len(pos["targets"]) - 1
            qty = pos["remaining"] if last and not pos["trail_atr"] else pos["qty"] * pct / 100
            pos["hit"] += 1
            self._close_part(pos, qty, price, bar.close_time, f"tp{pos['hit']}")
            if symbol not in self.positions:
                return
            if pos["hit"] == 1 and pos["breakeven"]:
                be = pos["entry"] * (1 + sign * (2 * self.fee_rate + self.slip))
                pos["stop"] = max(pos["stop"], be) if sign > 0 else min(pos["stop"], be)
        pos["best"] = max(pos["best"], bar.close) if sign > 0 else min(pos["best"], bar.close)
        if pos["trail_atr"] and atr and pos["hit"] >= len(pos["targets"]):
            level = pos["best"] - sign * pos["trail_atr"] * atr
            pos["stop"] = max(pos["stop"], level) if sign > 0 else min(pos["stop"], level)

    def on_funding(self, symbol: str, rate: float, price: float) -> None:
        pos = self.positions.get(symbol)
        if pos:
            sign = 1 if pos["direction"] == LONG else -1
            pos["funding"] += pos["remaining"] * price * rate * sign

    def close_all(self, symbol: str, price: float, ts: int, reason: str) -> None:
        pos = self.positions.get(symbol)
        if pos:
            self._close_part(pos, pos["remaining"], price, ts, reason)


def exit_lookback(n: int) -> int:
    """M = N/2, halves rounded up."""
    return int(math.floor(n / 2 + 0.5))


def donchian(candles: list[Candle], n: int) -> tuple[float, float] | None:
    """Upper channel (previous n highs) and exit channel (previous M lows), current bar excluded."""
    m = exit_lookback(n)
    if len(candles) < n + 1:
        return None
    return (max(c.high for c in candles[-n - 1:-1]), min(c.low for c in candles[-m - 1:-1]))


class S0Book:
    """Long-only Donchian ensemble. Each lookback holds 1/len of the S0 size; stops only ratchet up."""

    def __init__(self, sim: BenchmarkSim, lookbacks: list[int]):
        self.sim, self.lookbacks = sim, lookbacks
        self.legs: dict[str, dict[str, dict]] = {}
        self.pending: dict[str, list] = {}

    def state(self) -> dict:
        return {"legs": self.legs, "pending": self.pending}

    def load(self, state: dict) -> None:
        self.legs, self.pending = state["legs"], state["pending"]

    def target_share(self, symbol: str) -> float:
        return len(self.legs.get(symbol, {})) / len(self.lookbacks)

    def on_daily_close(self, symbol: str, candles: list[Candle]) -> None:
        """Decide on the close; fills happen in on_daily_open for the next bar."""
        if not candles:
            return
        legs = self.legs.setdefault(symbol, {})
        orders = []
        close = candles[-1].close
        for n in self.lookbacks:
            ch = donchian(candles, n)
            if ch is None:
                continue
            upper, lower = ch
            leg = legs.get(str(n))
            if leg:
                leg["stop"] = max(leg["stop"], lower)
                if close < leg["stop"]:
                    orders.append(["exit", n, 0.0])
            elif close > upper:
                orders.append(["enter", n, lower])
        self.pending[symbol] = orders

    def on_daily_open(self, symbol: str, bar: Candle) -> None:
        legs = self.legs.setdefault(symbol, {})
        fee = self.sim.fee_rate
        for action, n, stop in self.pending.pop(symbol, []):
            key = str(n)
            if action == "enter" and key not in legs:
                entry = self.sim._fill(bar.open, 1)
                if entry <= stop:
                    continue
                risk_cash = self.sim.balance * self.sim.risk_pct["S0"] / 100 / len(self.lookbacks)
                qty = risk_cash / (entry - stop)
                legs[key] = {"entry": entry, "qty": qty, "stop": stop, "entry_ts": bar.open_time,
                             "fees": entry * qty * fee, "funding": 0.0, "risk": risk_cash,
                             "balance_at_entry": self.sim.balance}
            elif action == "exit" and key in legs:
                self._exit(symbol, key, bar.open, bar.open_time)

    def _exit(self, symbol: str, key: str, price: float, ts: int) -> None:
        leg = self.legs[symbol].pop(key)
        fill = self.sim._fill(price, -1)
        fees = leg["fees"] + fill * leg["qty"] * self.sim.fee_rate
        net = (fill - leg["entry"]) * leg["qty"] - fees - leg["funding"]
        self.sim.balance += net
        self.sim.closed.append({
            "setup": "S0", "symbol": symbol, "direction": LONG, "lookback": int(key),
            "entry_ts": leg["entry_ts"], "exit_ts": ts, "entry": leg["entry"], "exit": fill, "net": net,
            "fees": fees, "funding": leg["funding"], "reason": "channel", "r": net / leg["risk"],
            "pct": net / leg["balance_at_entry"] * 100, "notional": leg["entry"] * leg["qty"]})

    def on_funding(self, symbol: str, rate: float, price: float) -> None:
        for leg in self.legs.get(symbol, {}).values():
            leg["funding"] += leg["qty"] * price * rate


__all__ = ["BenchmarkSim", "S0Book", "donchian", "exit_lookback", "RISK_PCT", "LONG", "SHORT"]
