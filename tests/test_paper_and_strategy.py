"""PAPER fill model, S0 channel maths, indicators, regime and setups."""
from fakes import SYM, candles, make_market, set_price, settings
from neeldesk.domain import Candle
from neeldesk.market import indicators as ind
from neeldesk.market import regime as rg
from neeldesk.store import MemoryStore
from neeldesk.strategy import signals
from neeldesk.strategy.sim import BenchmarkSim, S0Book, donchian, exit_lookback
from neeldesk.trading.base import OrderRejected
from neeldesk.trading.paper import PaperExecutor, walk
from neeldesk.trading.validate import liquidation_price, split_targets
from neeldesk.util import D, now_ms

import pytest


async def paper(**kw):
    market = make_market()
    ex = PaperExecutor(MemoryStore(), market, settings(**kw))
    await ex.load()
    return ex, market


def test_walking_the_book_pays_slippage():
    levels = [(D(100), D(1)), (D(101), D(1))]
    filled, avg = walk(levels, "BUY", D(3), None, D(10))
    assert filled == 3 and avg == (100 + 101 + D(101) * D("1.001")) / 3
    assert walk(levels, "BUY", D(3), D(100), D(10))[0] == 1


async def test_limit_needs_trade_through_after_the_queue_and_can_fill_partially():
    ex, market = await paper()
    market.set_book(SYM, [(D(99), D(5))], [(D("99.02"), D(5))])
    await ex.place_limit(SYM, "BUY", D(10), D(99), "r1")
    await ex.on_trade(SYM, D(99), D(3))  # touch: only eats the queue ahead
    assert (await ex.get_order(SYM, "r1")).filled_qty == 0
    await ex.on_trade(SYM, D("98.99"), D(6))  # through: 2 still ahead, 4 for us
    order = await ex.get_order(SYM, "r1")
    assert order.status == "PARTIALLY_FILLED" and order.filled_qty == 4
    await ex.on_trade(SYM, D("98.5"), D(100))
    assert (await ex.get_order(SYM, "r1")).status == "FILLED"
    assert (await ex.positions())[SYM].qty == 10
    fees = sum(f.fee for f in await ex.fills(SYM, 0))
    assert fees == D(990) * D("0.0002")  # maker


async def test_stop_triggers_on_mark_and_gaps_through():
    ex, market = await paper()
    await ex.order(SYM, "BUY", D(2), "e1")
    await ex.place_trigger(SYM, "SELL", D(2), D(95), "s1", "STOP_MARKET")
    market.lasts[SYM] = (D(90), now_ms())  # last price alone does not trigger a MARK_PRICE stop
    await ex.on_mark(SYM)
    assert SYM in await ex.positions()
    set_price(market, "92")
    await ex.on_mark(SYM)
    assert await ex.positions() == {} and (await ex.get_order(SYM, "s1", True)).avg_price == D("91.99")
    exit_fill = (await ex.fills(SYM, 0))[-1]
    assert exit_fill.price_pess < exit_fill.price <= exit_fill.price_opt


async def test_would_trigger_stop_is_refused_like_the_exchange():
    ex, _ = await paper()
    with pytest.raises(OrderRejected) as exc:
        await ex.place_trigger(SYM, "SELL", D(1), D(101), "s", "STOP_MARKET")
    assert exc.value.would_trigger


async def test_funding_accrues_at_the_funding_time():
    ex, market = await paper()
    clock = {"t": now_ms()}
    ex.clock = lambda: clock["t"]
    market.funding[SYM] = {"rate": "0.001", "next_time": clock["t"] + 1000}
    await ex.order(SYM, "BUY", D(2), "e1")
    before = ex.wallet
    await ex.on_mark(SYM)
    assert ex.wallet == before
    clock["t"] += 2000
    market.books[SYM].ts = market.marks[SYM] and clock["t"]
    await ex.on_mark(SYM)
    assert before - ex.wallet == D(2) * D(100) * D("0.001")


async def test_liquidation_loses_the_isolated_margin():
    ex, market = await paper()
    await ex.prepare(SYM, 20)
    await ex.order(SYM, "BUY", D(100), "e1")
    margin = (await ex.positions())[SYM].margin
    before = ex.wallet
    set_price(market, "90")
    await ex.on_mark(SYM)
    assert await ex.positions() == {} and before - ex.wallet >= margin


async def test_downtime_catch_up_assumes_a_touched_stop_was_hit():
    ex, market = await paper()
    await ex.order(SYM, "BUY", D(2), "e1")
    await ex.place_trigger(SYM, "SELL", D(2), D(95), "s1", "STOP_MARKET")
    ex.seen_ms = now_ms() - 600_000

    class Klines:
        async def klines(self, *a, **k):
            return [[0, "100", "101", "94", "99"]]

    ex.client = Klines()
    await ex.catch_up()
    assert await ex.positions() == {}


def test_liquidation_formula():
    long = liquidation_price("LONG", D(100), D(1), D(10), D("0.01"))
    short = liquidation_price("SHORT", D(100), D(1), D(10), D("0.01"))
    assert round(long, 4) == D("90.9091") and round(short, 4) == D("108.9109")


def test_split_targets_rules():
    info = make_market().symbols[SYM]
    targets = [(D(106), D(30)), (D(112), D(30))]
    assert [q for _, q in split_targets(D("1.000"), targets, info, D(100))] == [D("0.300"), D("0.300")]
    assert split_targets(D("0.060"), targets, info, D(100)) == [(D("106.00"), D("0.060"))]


# ---- S0 ------------------------------------------------------------------------------------------
def day(i, high, low, close, open_=None):
    return Candle(i * 86_400_000, open_ or close, high, low, close, 1.0, (i + 1) * 86_400_000 - 1)


def test_exit_lookback_rounds_halves_up():
    assert [exit_lookback(n) for n in (5, 10, 15, 150, 250)] == [3, 5, 8, 75, 125]


def test_donchian_uses_completed_previous_candles_only():
    series = [day(i, 10 + i, 5 + i, 8 + i) for i in range(6)]
    assert donchian(series, 5) == (14, 7)  # highs of days 0-4, lows of days 2-4
    assert donchian(series[:5], 5) is None


def test_s0_enters_on_strict_break_and_stop_only_ratchets_up():
    sim = BenchmarkSim(10_000, fee_rate=0, slippage_bps=0)
    book = S0Book(sim, [5])
    series = [day(i, 100, 90, 95) for i in range(5)]
    series.append(day(5, 101, 95, 100))  # equal to the channel: not a breakout
    book.on_daily_close(SYM, series)
    assert book.pending[SYM] == []
    series.append(day(6, 103, 96, 102))
    book.on_daily_close(SYM, series)
    assert book.pending[SYM] == [["enter", 5, 90]]
    book.on_daily_open(SYM, day(7, 105, 101, 104, open_=102))
    leg = book.legs[SYM]["5"]
    assert leg["qty"] == pytest.approx(10_000 * 0.002 / (102 - 90))
    assert book.target_share(SYM) == 1.0
    for i, low in enumerate((101, 102, 103), start=7):
        series.append(day(i, 110, low, 108))
        book.on_daily_close(SYM, series)
    assert book.legs[SYM]["5"]["stop"] == 96  # lows of the previous 3 completed days
    series.append(day(10, 110, 80, 107))
    book.on_daily_close(SYM, series)
    assert book.legs[SYM]["5"]["stop"] == 101
    series.append(day(11, 110, 90, 107))  # the exit channel falls to 80, the stop does not
    book.on_daily_close(SYM, series)
    assert book.legs[SYM]["5"]["stop"] == 101 and book.pending[SYM] == []


def test_benchmark_takes_stop_before_target_and_moves_to_breakeven():
    sim = BenchmarkSim(10_000, fee_rate=0, slippage_bps=0)
    sig = signals.Signal("S1", SYM, "LONG", 0, 100, 95, [(105, 30), (110, 30)], 2.5, True)
    sim.submit(sig)
    sim.on_bar(SYM, Candle(1, 100, 106, 99, 104, 1, 2))
    assert sim.positions[SYM]["stop"] == 100 and sim.positions[SYM]["hit"] == 1
    sim.on_bar(SYM, Candle(3, 104, 112, 98, 100, 1, 4))  # both stop and target in one bar
    assert sim.closed[0]["reason"] == "stop"


# ---- indicators, regime, setups -------------------------------------------------------------------
def test_indicators():
    assert ind.ema([1, 2, 3, 4], 2)[-1] == pytest.approx(3.5)
    assert ind.rsi([float(i) for i in range(20)])[-1] == 100.0
    assert ind.atr(candles("15m", 30))[-1] > 0
    assert ind.adx(candles("15m", 80))[-1] is not None
    assert ind.vwap(candles("15m", 5))[-1] > 0


def trend(tf, n=200, step=0.5, start=100.0):
    out = []
    for i, c in enumerate(candles(tf, n)):
        base = start + i * step
        out.append(Candle(c.open_time, base, base + step + 0.2, base - 0.2, base + step, 100, c.close_time, 50))
    return out


def test_regime():
    assert rg.classify(trend("1h")) == rg.TREND_UP
    assert rg.classify(trend("1h", step=-0.3, start=200)) == rg.TREND_DOWN
    assert rg.classify(trend("1h")[:20]) == rg.UNKNOWN
    assert rg.classify(trend("1h"), news_shock=True) == rg.SHOCK


def test_s1_trend_pullback_and_no_lookahead():
    m15, h1, h4 = trend("15m", 200, 0.1), trend("1h"), trend("4h")
    last = m15[-1]
    ema20 = ind.ema([c.close for c in m15], 20)[-1]
    m15[-1] = Candle(last.open_time, last.open, last.close + 0.1, ema20 - 0.3, last.close, 100, last.close_time, 50)
    found = signals.detect(signals.SetupInput(SYM, m15, h1, h4))
    s1 = next(s for s in found if s.setup == "S1")
    assert s1.direction == "LONG" and s1.stop < s1.price and s1.targets[0][0] > s1.price
    assert signals.detect(signals.SetupInput(SYM, m15[:30], h1, h4)) == []
