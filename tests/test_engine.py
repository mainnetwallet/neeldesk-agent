"""The same scenarios run against both executors."""
from fakes import SYM, plan, set_price
from neeldesk.util import D, now_ms, iso


async def open_long(rig, **kw):
    t = await rig.engine.arm(plan(**kw))
    return t


async def test_entry_is_protected_and_sized_exactly_as_asked(rig):
    t = await open_long(rig)
    assert (t.state, t.protection) == ("OPEN", "PROTECTED")
    # 50% of 1000 USDT as margin at 5x, at the zone's far edge 100.5: never clamped or resized.
    assert D(t.entry_qty) == (D(1000) * D("0.5") * 5 / D("100.5")).quantize(D("0.001"), rounding="ROUND_DOWN")
    assert t.leverage == 5
    stops = await rig.stops()
    assert len(stops) == 1 and stops[0].qty == D(t.open_qty) and stops[0].price == D(95)
    assert len(await rig.targets()) == 2


async def test_impossible_orders_are_rejected_without_sending_anything(rig):
    cases = {
        "BELOW_MINIMUM": dict(margin_pct=0.01),
        "INSUFFICIENT_MARGIN": dict(margin_pct=150),
        "WRONG_SIDE_STOP": dict(stop_loss=101),
        "LEVERAGE_BRACKET": dict(leverage=125, margin_pct=1),
        "STOP_BEYOND_LIQUIDATION": dict(leverage=20, margin_pct=5, stop_loss=90),
    }
    for i, (code, change) in enumerate(cases.items()):
        t = await rig.engine.arm(plan(plan_id=f"x{i}", **change))
        assert t.state == "REJECTED" and code in t.reason, (code, t.reason)
    assert await rig.positions() == {}


async def test_wide_spread_and_stale_feed_block_a_market_entry(rig):
    rig.market.set_book(SYM, [(D("99"), D(10))], [(D("100"), D(10))])
    assert "SPREAD" in (await rig.engine.arm(plan(plan_id="a"))).reason
    set_price(rig.market, "100")
    rig.market.books[SYM].ts = now_ms() - 120_000
    assert "STALE_DATA" in (await rig.engine.arm(plan(plan_id="b"))).reason


async def test_stop_fill_closes_the_trade_and_cleans_up_targets(rig):
    await open_long(rig)
    await rig.price("94.9")
    await rig.engine.tick()
    t = await rig.trade()
    assert t["state"] == "CLOSED" and t["reason"] == "stop"
    assert D(t["net"]) < 0 and -1.4 < t["r"] < -0.9
    assert await rig.positions() == {} and await rig.stops() == [] and await rig.targets() == []


async def test_gap_past_the_stop_fills_at_the_gap_price(rig):
    await open_long(rig)
    await rig.price("80")
    t = await rig.trade()
    assert t["state"] == "CLOSED" and D(t["exit_avg"]) < D("81")
    assert t["r"] < -3


async def test_target_fill_resizes_the_stop(rig):
    t = await open_long(rig)
    before = D(t.open_qty)
    await rig.price("106.2")
    t = await rig.trade()
    assert D(t["open_qty"]) < before and t["protection"] == "PROTECTED"
    stops = await rig.stops()
    assert len(stops) == 1 and stops[0].qty == D(t["open_qty"])


async def test_duplicate_events_do_not_double_count(rig):
    await open_long(rig)
    first = await rig.trade()
    for _ in range(3):
        await rig.engine.on_venue_event(SYM)
        await rig.engine.tick()
    assert (await rig.trade())["entry_qty"] == first["entry_qty"]
    assert (await rig.trade())["fees"] == first["fees"]
    assert len(await rig.stops()) == 1


async def test_same_plan_twice_is_idempotent(rig):
    a = await open_long(rig)
    b = await open_long(rig)
    assert a.id == b.id and len(await rig.stops()) == 1
    assert (await rig.positions())[SYM].qty == D(a.open_qty)


async def test_one_active_trade_per_symbol_and_unfilled_plan_is_replaced(rig):
    trigger = {"type": "STOP_ENTRY", "timeframe": "15m", "price": 100.4}
    await rig.engine.arm(plan(plan_id="old", trigger=trigger))
    await rig.engine.arm(plan(plan_id="new", trigger=trigger))
    assert (await rig.trade("old"))["state"] == "INVALIDATED"
    await rig.price("100.45")
    assert (await rig.trade("new"))["state"] == "OPEN"
    third = await rig.engine.arm(plan(plan_id="third"))
    assert third.state == "REJECTED" and "SYMBOL_BUSY" in third.reason


async def test_triggers_wait_and_expire(rig):
    far = {"type": "LIMIT_TOUCH", "timeframe": "15m", "price": 99}
    await rig.engine.arm(plan(trigger=far, entry_zone=[98.5, 99.2]))
    assert (await rig.trade())["state"] == "ARMED" and await rig.positions() == {}
    live = rig.engine.trades[f"{rig.engine.book}:p1"]
    live.plan["valid_until"] = iso(now_ms() - 1)
    await rig.engine.tick()
    assert (await rig.trade())["state"] == "EXPIRED"


async def test_close_trigger_fires_on_the_closed_candle_only(rig):
    await rig.engine.arm(plan(trigger={"type": "CLOSE_ABOVE", "timeframe": "15m", "price": 100.3}))
    await rig.price("100.45")
    assert (await rig.trade())["state"] == "ARMED"
    from neeldesk.domain import Candle
    now = now_ms()
    await rig.engine.on_candle(SYM, "15m", Candle(now - 900_000, 100, 101, 99, 100.45, 1, now + 1))
    assert (await rig.trade())["state"] == "OPEN"


async def test_price_invalidation(rig):
    await rig.engine.arm(plan(trigger={"type": "STOP_ENTRY", "timeframe": "15m", "price": 101},
                              entry_zone=[100.9, 101.3],
                              invalidation=[{"type": "PRICE_BELOW", "timeframe": "15m", "price": 98}]))
    await rig.price("97.5")
    assert (await rig.trade())["state"] == "INVALIDATED"


async def test_short_side(rig):
    t = await rig.engine.arm(plan(direction="SHORT"))
    assert t.protection == "PROTECTED" and (await rig.positions())[SYM].qty < 0
    await rig.price("105.5")
    assert (await rig.trade())["state"] == "CLOSED"
    assert D((await rig.trade())["net"]) < 0


async def test_position_manager_cannot_widen_a_stop_or_average_down(rig):
    t = await open_long(rig, margin_pct=20.0)
    assert "WIDENS_STOP" in await rig.engine.manage(t.id, "TIGHTEN_STOP", stop=90)
    await rig.price("99")
    assert "AVERAGING_DOWN" in await rig.engine.manage(t.id, "ADD", margin_pct=5)
    await rig.price("102")
    assert await rig.engine.manage(t.id, "TIGHTEN_STOP", stop=99.5) == "OK"
    assert [s.price for s in await rig.stops()] == [D("99.50")]
    before = (await rig.positions())[SYM].qty
    assert await rig.engine.manage(t.id, "ADD", margin_pct=5) == "OK"
    after = (await rig.positions())[SYM].qty
    assert after > before and [s.qty for s in await rig.stops()] == [after]
    assert await rig.engine.manage(t.id, "REDUCE", close_pct=50) == "OK"
    left = (await rig.positions())[SYM].qty
    assert left < after and [s.qty for s in await rig.stops()] == [left]
    assert await rig.engine.manage(t.id, "CLOSE", reason="done") == "OK"
    assert await rig.positions() == {} and await rig.stops() == []


async def test_position_too_small_to_split_uses_a_single_exit(rig):
    t = await open_long(rig, margin_pct=0.15, leverage=5)  # about 7.5 USDT notional, minimum 5
    assert t.state == "OPEN"
    targets = await rig.targets()
    assert len(targets) == 1 and targets[0].qty == D(t.open_qty)


async def test_margin_reservation_is_released(rig):
    await open_long(rig)
    assert rig.engine.reservations == {}
    assert all(r["released"] for r in await rig.store.find("reservations"))
    rig.engine.reservations["x"] = D(100)
    assert rig.engine.available(D(1000)) == D(1000) - D(100) - D(10)  # 1% buffer
