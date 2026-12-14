"""Code-only backtest with walk-forward selection. Agents are never run over history."""
from __future__ import annotations

import bisect
import itertools
import math
from collections.abc import Callable

from ..domain import Candle
from ..market import indicators as ind
from ..market import regime as rg
from ..stats import bootstrap, max_drawdown, sharpe, trade_stats
from ..strategy.signals import DEFAULTS, SetupInput, detect
from ..strategy.sim import BenchmarkSim, S0Book
from .data import resample

DAY = 86_400_000
GRID = {"s1_stop_atr": [1.5, 2.0], "s2_vol_ratio": [1.5, 2.0], "trail_atr": [2.5, 3.0]}
WINDOW = 200


class SymbolHistory:
    """One symbol's 15m history with derived timeframes, funding and open interest."""

    def __init__(self, symbol: str, m15: list[Candle], funding=(), oi=()):
        self.symbol, self.m15 = symbol, m15
        self.h1, self.h4, self.d1 = resample(m15, "1h"), resample(m15, "4h"), resample(m15, "1d")
        self.funding = sorted(funding)
        self.oi = sorted(oi)
        self.times = {tf: [c.close_time for c in s] for tf, s in
                      (("h1", self.h1), ("h4", self.h4), ("d1", self.d1))}
        self.funding_times = [t for t, _ in self.funding]
        self.oi_times = [t for t, _ in self.oi]
        self.atr = ind.atr(m15)
        self.index = {c.open_time: i for i, c in enumerate(m15)}
        self._regimes: dict[tuple[str, int], str] = {}

    def upto(self, tf: str, ts: int) -> int:
        return bisect.bisect_right(self.times[tf], ts)

    def regime(self, tf: str, count: int, shock: float) -> str:
        key = (tf, count)
        if key not in self._regimes:
            series = self.h1 if tf == "h1" else self.h4
            self._regimes[key] = rg.classify(series[max(0, count - WINDOW):count], shock)
        return self._regimes[key]


def simulate(histories: dict[str, SymbolHistory], params: dict, universe: Callable[[int], set[str]],
             *, balance=10_000.0, fee=0.0005, slippage_bps=5.0, lookbacks=(5, 10, 20, 30, 60, 90, 150, 250, 360),
             setups=("S0", "S1", "S2", "S3", "S4"), progress=None) -> dict:
    """Bar by bar across all symbols. Decisions use only data closed at that bar."""
    sim = BenchmarkSim(balance, fee, slippage_bps)
    s0_sim = BenchmarkSim(balance, fee, slippage_bps)
    s0 = S0Book(s0_sim, list(lookbacks))
    p = {**DEFAULTS, **params}
    stamps = sorted({c.open_time for h in histories.values() for c in h.m15})
    daily_equity: list[tuple[int, float]] = []
    for n, ts in enumerate(stamps):
        members = universe(ts)
        for symbol, h in histories.items():
            i = h.index.get(ts)
            if i is None:
                if symbol in sim.positions and h.m15 and h.m15[-1].close_time < ts:  # delisted
                    sim.close_all(symbol, h.m15[-1].close, h.m15[-1].close_time, "delisted")
                continue
            bar = h.m15[i]
            lo = bisect.bisect_left(h.funding_times, bar.open_time)
            for t, rate in h.funding[lo:bisect.bisect_right(h.funding_times, bar.close_time)]:
                sim.on_funding(symbol, rate, bar.open)
                s0.on_funding(symbol, rate, bar.open)
            if "S0" in setups and bar.open_time % DAY == 0:
                s0.on_daily_open(symbol, bar)
            sim.on_bar(symbol, bar, h.atr[i])
            if "S0" in setups and (bar.close_time + 1) % DAY == 0 and (symbol in members or s0.legs.get(symbol)):
                count = h.upto("d1", bar.close_time)
                s0.on_daily_close(symbol, h.d1[max(0, count - 400):count])
                if symbol not in members:  # exits only for coins that left the universe
                    s0.pending[symbol] = [o for o in s0.pending.get(symbol, []) if o[0] == "exit"]
            if symbol not in members or symbol in sim.positions or i < WINDOW // 2:
                continue
            n1, n4 = h.upto("h1", bar.close_time), h.upto("h4", bar.close_time)
            if n1 < 70 or n4 < 30:
                continue
            f = bisect.bisect_right(h.funding_times, bar.close_time) - 1
            o = bisect.bisect_right(h.oi_times, bar.close_time)
            x = SetupInput(symbol, h.m15[max(0, i + 1 - WINDOW):i + 1], h.h1[max(0, n1 - WINDOW):n1],
                           h.h4[max(0, n4 - WINDOW):n4], h.funding[f][1] if f >= 0 else None,
                           [v for _, v in h.oi[max(0, o - 1440):o:3]],
                           h.regime("h1", n1, p["shock_atr_mult"]), h.regime("h4", n4, p["shock_atr_mult"]))
            for signal in detect(x, p):
                if signal.setup in setups and sim.submit(signal):
                    break
        if (ts + 900_000) % DAY == 0:
            equity = sim.balance + s0_sim.balance - balance
            daily_equity.append((ts + 900_000, equity))
        if progress and n % 2000 == 0:
            progress(n / max(1, len(stamps)))
    return {"trades": sorted(sim.closed + s0_sim.closed, key=lambda t: t["exit_ts"]), "equity": daily_equity}


def walk_forward_windows(start: int, end: int, train_days=180, valid_days=60, test_days=60,
                         final_days=90) -> tuple[list[dict], tuple[int, int]]:
    """Rolling train/validation/test windows, plus a final period no choice ever sees."""
    final = (end - final_days * DAY, end)
    windows, cursor = [], start
    while cursor + (train_days + valid_days + test_days) * DAY <= final[0]:
        a = cursor + train_days * DAY
        b = a + valid_days * DAY
        windows.append({"train": (cursor, a), "valid": (a, b), "test": (b, b + test_days * DAY)})
        cursor += test_days * DAY
    return windows, final


def within(trades: list[dict], window: tuple[int, int], embargo_ms: int = 2 * DAY) -> list[dict]:
    """Purged: the trade must open after the embargo and close before the window ends."""
    lo, hi = window
    return [t for t in trades if t["entry_ts"] >= lo + embargo_ms and t["exit_ts"] < hi]


def _score(trades: list[dict]) -> float:
    if len(trades) < 10:
        return -math.inf
    return sum(t["r"] for t in trades if t["setup"] != "S0") / max(1, sum(t["setup"] != "S0" for t in trades))


def _summary(trades: list[dict]) -> dict:
    core = [t for t in trades if t["setup"] == "S0"]
    rest = [t for t in trades if t["setup"] != "S0"]
    by_setup = {s: trade_stats([t for t in trades if t["setup"] == s]) for s in sorted({t["setup"] for t in trades})}
    return {"S0": trade_stats(core), "S1_S4": trade_stats(rest), "by_setup": by_setup}


def buy_and_hold(histories: dict[str, SymbolHistory], start: int, end: int, target_vol: float) -> dict:
    """Equal-weight daily returns of the same coins, scaled to the strategy's volatility."""
    by_day: dict[int, list[float]] = {}
    for h in histories.values():
        for prev, cur in zip(h.d1, h.d1[1:]):
            if start <= cur.close_time <= end and cur.open_time - prev.open_time == DAY:
                by_day.setdefault(cur.close_time, []).append(cur.close / prev.close - 1)
    returns = [sum(v) / len(v) for _, v in sorted(by_day.items())]
    if len(returns) < 2:
        return {"return_pct": None}
    mean = sum(returns) / len(returns)
    vol = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1))
    scale = target_vol / vol if vol else 0.0
    equity = [1.0]
    for r in returns:
        equity.append(equity[-1] * (1 + r * scale))
    return {"return_pct": (equity[-1] - 1) * 100, "max_drawdown_pct": max_drawdown(equity),
            "sharpe": sharpe([r * scale for r in returns]), "scale": scale}


def _performance(equity: list[tuple[int, float]], window: tuple[int, int], balance: float) -> dict:
    values = [balance] + [v for t, v in equity if window[0] <= t <= window[1]]
    returns = [b / a - 1 for a, b in zip(values, values[1:]) if a]
    mean = sum(returns) / len(returns) if returns else 0.0
    vol = math.sqrt(sum((r - mean) ** 2 for r in returns) / max(1, len(returns) - 1)) if returns else 0.0
    return {"return_pct": (values[-1] / values[0] - 1) * 100, "max_drawdown_pct": max_drawdown(values),
            "sharpe": sharpe(returns), "daily_vol": vol,
            "return_ci": bootstrap(returns, lambda s: (math.prod(1 + r for r in s) - 1) * 100)}


def walk_forward(histories: dict[str, SymbolHistory], universe, *, grid: dict | None = None,
                 balance=10_000.0, progress=None, window_days: dict | None = None, **sim_kw) -> dict:
    """Parameters are chosen on train and validation only; the final period is evaluated once."""
    grid = grid or GRID
    sets = [dict(zip(grid, values)) for values in itertools.product(*grid.values())]
    start = min(h.m15[0].open_time for h in histories.values() if h.m15)
    end = max(h.m15[-1].close_time for h in histories.values() if h.m15)
    windows, final = walk_forward_windows(start, end, **(window_days or {}))
    runs = []
    for i, params in enumerate(sets):
        runs.append(simulate(histories, params, universe, balance=balance, **sim_kw))
        if progress:
            progress((i + 1) / len(sets))
    out_of_sample, chosen = [], []
    for w in windows:
        best = max(range(len(sets)),
                   key=lambda i: min(_score(within(runs[i]["trades"], w["train"])),
                                     _score(within(runs[i]["trades"], w["valid"]))))
        chosen.append({**{k: list(v) for k, v in w.items()}, "params": sets[best]})
        out_of_sample += within(runs[best]["trades"], w["test"])
    history_window = (start, final[0])
    best = max(range(len(sets)), key=lambda i: _score(within(runs[i]["trades"], history_window)))
    final_trades = within(runs[best]["trades"], final)
    final_perf = _performance(runs[best]["equity"], final, balance)
    labels = ["PROXY_SLIPPAGE"]
    return {
        "labels": labels, "symbols": sorted(histories), "start": start, "end": end,
        "windows": chosen, "walk_forward_test": _summary(out_of_sample),
        "final_out_of_sample": {"window": list(final), "params": sets[best], "stats": _summary(final_trades),
                                "performance": final_perf,
                                "buy_and_hold_same_vol": buy_and_hold(histories, *final, final_perf["daily_vol"])},
        "parameter_sets_tried": len(sets), "setups_tried": len(sim_kw.get("setups", ("S0", "S1", "S2", "S3", "S4"))),
        "overfitting_note": (
            f"{len(sets)} parameter sets were compared. The best of several looks better than it is; only the "
            "final out-of-sample period was untouched by that choice. Few independent samples (especially daily "
            "S0) make wide intervals expected. 30 trades is a floor for showing a statistic, not proof of an edge."),
        "slippage_note": f"Historical L2 depth is not used; a flat {sim_kw.get('slippage_bps', 5.0)} bps proxy is applied.",
    }
