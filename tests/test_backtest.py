import io
import zipfile

import httpx

from fakes import SYM, candles
from neeldesk.backtest.data import History, months, parse_klines, resample
from neeldesk.backtest.run import SymbolHistory, simulate, walk_forward, walk_forward_windows, within, DAY
from neeldesk.domain import Candle
from neeldesk.stats import bootstrap, trade_stats
from neeldesk.store import MemoryStore
from neeldesk.strategy.shadow import ShadowBook


def wave(n, step=900_000):
    """Trending waves with pullbacks, enough to produce some signals."""
    import math

    out = []
    for i in range(n):
        base = 100 + i * 0.01 + math.sin(i / 40) * 3
        nxt = 100 + (i + 1) * 0.01 + math.sin((i + 1) / 40) * 3
        out.append(Candle(i * step, base, max(base, nxt) + 0.2, min(base, nxt) - 0.2, nxt,
                          100 + (i % 13) * 10, (i + 1) * step - 1, 50))
    return out


def test_months_and_resample():
    assert months("2025-11", "2026-02") == ["2025-11", "2025-12", "2026-01", "2026-02"]
    hours = resample(wave(9), "1h")
    assert len(hours) == 2 and hours[0].close_time == 3_600_000 - 1  # the partial hour is not emitted


def test_history_reads_zips_with_and_without_header(tmp_path):
    row = "1700000000000,1,2,0.5,1.5,10,1700000899999,15,3,4,6,0"
    assert parse_klines("open_time,open\n" + row) == parse_klines(row)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("x.csv", row)
    history = History(tmp_path / "with space", httpx.MockTransport(
        lambda r: httpx.Response(200, content=buffer.getvalue()) if "2023-11" in str(r.url) else httpx.Response(404)))
    assert history.klines("AAAUSDT", "15m", "2023-11")[0].volume == 10
    assert history.klines("AAAUSDT", "15m", "2023-10") == []


def test_simulation_charges_funding_and_has_no_lookahead():
    bars = wave(3000)
    funding = [(t, 0.0001) for t in range(0, bars[-1].close_time, 28_800_000)]
    history = SymbolHistory(SYM, bars, funding)
    full = simulate({SYM: history}, {}, lambda ts: {SYM}, lookbacks=(5, 10))
    half = SymbolHistory(SYM, bars[:1500], [f for f in funding if f[0] <= bars[1499].close_time])
    early = simulate({SYM: half}, {}, lambda ts: {SYM}, lookbacks=(5, 10))
    cutoff = bars[1499].close_time
    assert full["trades"], "the fixture should produce trades"
    # Appending future data never changes a trade that had already closed.
    assert early["trades"] == [t for t in full["trades"] if t["exit_ts"] <= cutoff]
    assert any(t["funding"] != 0 for t in full["trades"])


def test_walk_forward_windows_are_purged_and_final_period_is_separate():
    windows, final = walk_forward_windows(0, 500 * DAY)
    assert final == (410 * DAY, 500 * DAY)
    assert all(w["test"][1] <= final[0] for w in windows) and len(windows) == 2
    trades = [{"entry_ts": 1 * DAY, "exit_ts": 3 * DAY}, {"entry_ts": 5 * DAY, "exit_ts": 6 * DAY},
              {"entry_ts": 5 * DAY, "exit_ts": 20 * DAY}]
    assert within(trades, (0, 10 * DAY)) == [trades[1]]


def test_walk_forward_report():
    history = SymbolHistory(SYM, wave(96 * 60))
    result = walk_forward({SYM: history}, lambda ts: {SYM}, grid={"trail_atr": [2.0, 3.0]},
                          window_days=dict(train_days=20, valid_days=8, test_days=8, final_days=10),
                          lookbacks=(5, 10))
    assert result["labels"] == ["PROXY_SLIPPAGE"] and result["parameter_sets_tried"] == 2
    assert result["windows"] and "buy_and_hold_same_vol" in result["final_out_of_sample"]


def test_statistics_are_withheld_below_thirty_trades():
    few = [{"net": 1, "r": 1}] * 29
    assert trade_stats(few)["win_rate"] is None and bootstrap([1.0] * 29, sum) is None
    many = [{"net": 1, "r": 1}, {"net": -1, "r": -1}] * 15
    stats = trade_stats(many)
    assert stats["win_rate"] == 50 and stats["profit_factor"] == 1 and stats["expectancy_ci"]


async def test_shadow_book_survives_restart():
    from fakes import make_market, settings

    market, store = make_market(), MemoryStore()
    book = ShadowBook(store, market, settings())
    await book.load()
    await book.on_candle(SYM, "1d", market.closed(SYM, "1d")[-1])
    await book.on_candle(SYM, "15m", market.closed(SYM, "15m")[-1])
    again = ShadowBook(store, market, settings())
    await again.load()
    assert again.s0.state() == book.s0.state() and again.sim.balance == 10_000
    assert candles("1h", 3)
