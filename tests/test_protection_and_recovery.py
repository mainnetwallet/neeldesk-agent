"""Failure handling: rejected stops, unknown order states, partial fills, restarts, foreign activity."""
import pytest

from fakes import SYM, plan, set_price
from neeldesk.trading.base import OrderRejected, client_id
from neeldesk.util import D, now_ms


def fail_stops(rig, times, then=None):
    """Make the venue refuse the next `times` stop placements."""
    original = rig.engine.ex.place_trigger
    left = {"n": times}

    async def place(symbol, side, qty, trigger, cid, kind):
        if kind == "STOP_MARKET" and left["n"] > 0:
            left["n"] -= 1
            raise OrderRejected("injected stop rejection")
        return await original(symbol, side, qty, trigger, cid, kind)

    rig.engine.ex.place_trigger = place
    return left


async def test_stop_rejected_once_is_retried(rig):
    fail_stops(rig, 1)
    t = await rig.engine.arm(plan())
    assert t.protection == "PROTECTED" and len(await rig.stops()) == 1


async def test_stop_that_cannot_be_placed_closes_the_position_and_alerts(rig):
    fail_stops(rig, 99)
    t = await rig.engine.arm(plan())
    assert t.state == "CLOSED" and "stop could not be placed" in t.reason
    assert await rig.positions() == {}
    assert any(level == "CRITICAL" for level, _ in rig.alerts)


async def test_rejected_close_leaves_unprotected_and_blocks_new_entries(make_rig):
    rig = await make_rig("live")
    fail_stops(rig, 99)
    rig.venue.inject("POST /fapi/v1/order", "ok", (400, -2022, "no"), (400, -2022, "no"), (400, -2022, "no"))
    t = await rig.engine.arm(plan())
    assert (t.state, t.protection) == ("OPEN", "UNPROTECTED")
    assert await rig.events("CLOSE_FAILED")
    assert not rig.engine.all_protected()


async def test_stop_removed_at_the_venue_is_replaced(rig):
    t = await rig.engine.arm(plan())
    await rig.engine.ex.cancel(SYM, t.stop_cid, True)
    assert await rig.stops() == []
    await rig.engine.tick()
    assert len(await rig.stops()) == 1 and (await rig.trade())["protection"] == "PROTECTED"


async def test_partial_fill_sizes_the_stop_to_what_filled(rig):
    if rig.kind == "paper":
        set_price(rig.market, "100", depth="5")  # 5 per level, two levels
    else:
        rig.venue.fill_cap = D(10)
    t = await rig.engine.arm(plan())
    assert t.state == "OPEN" and D(t.open_qty) == D(10)
    assert [s.qty for s in await rig.stops()] == [D(10)]


async def test_unknown_order_that_executed_is_found_by_query(make_rig):
    rig = await make_rig("live")
    rig.venue.inject("POST /fapi/v1/order", "timeout_after")
    t = await rig.engine.arm(plan())
    assert (t.state, t.protection) == ("OPEN", "PROTECTED")
    assert sum(1 for m, p, _ in rig.venue.requests if (m, p) == ("POST", "/fapi/v1/order")) == 1


async def test_unknown_order_that_never_arrived_is_rejected_after_queries(make_rig):
    rig = await make_rig("live")
    rig.venue.inject("POST /fapi/v1/order", "timeout")
    t = await rig.engine.arm(plan())
    assert t.state == "ENTERING"
    for _ in range(3):
        await rig.engine.tick()
    assert (await rig.trade())["state"] == "REJECTED"
    assert await rig.positions() == {} and rig.engine.reservations == {}


async def test_unknown_stop_state_does_not_create_a_second_stop(make_rig):
    rig = await make_rig("live")
    rig.venue.inject("POST /fapi/v1/algoOrder", "timeout_after")
    t = await rig.engine.arm(plan())
    assert t.protection == "PROTECTED" and len(await rig.stops()) == 1


@pytest.mark.parametrize("status", [429, 503])
async def test_rate_limit_and_server_error_on_entry_fail_closed(make_rig, status):
    rig = await make_rig("live")
    rig.venue.inject("POST /fapi/v1/order", (status, -1003 if status == 429 else -1000, "nope"))
    await rig.engine.arm(plan())
    for _ in range(4):
        await rig.engine.tick()
    assert (await rig.trade())["state"] == "REJECTED" and await rig.positions() == {}


async def test_restart_keeps_state_and_protection(rig):
    await rig.engine.arm(plan())
    before = await rig.trade()
    again = await rig.restart()
    after = await again.trade()
    assert (after["state"], after["protection"], after["open_qty"]) == ("OPEN", "PROTECTED", before["open_qty"])
    assert len(await again.stops()) == 1


async def test_restart_between_entry_and_stop_places_the_stop(make_rig):
    rig = await make_rig("live")

    async def crash(*args, **kwargs):
        raise SystemExit("process died before the stop was placed")

    rig.engine._protect = crash
    with pytest.raises(SystemExit):
        await rig.engine.arm(plan())
    assert await rig.stops() == []
    again = await rig.restart()
    assert len(await again.stops()) == 1 and (await again.trade())["protection"] == "PROTECTED"


async def test_foreign_position_is_skipped_and_never_touched(make_rig):
    rig = await make_rig("live")
    rig.venue.pos[SYM] = [D(3), D(100)]  # opened by hand
    await rig.desk.reconcile()
    assert SYM in rig.engine.foreign
    t = await rig.engine.arm(plan())
    assert t.state == "REJECTED" and "FOREIGN" in t.reason
    await rig.desk.kill_switch("test")
    assert rig.venue.pos[SYM] == [D(3), D(100)]
    assert not [r for r in rig.venue.requests if r[0] != "GET"]


async def test_orphan_is_cancelled_and_foreign_order_is_left(make_rig):
    rig = await make_rig("live")
    orphan = client_id("abcd1234", "gone", "S", 1)
    for cid in (orphan, "my-manual-order"):
        rig.venue.algos[cid] = {"algoId": 1, "clientAlgoId": cid, "symbol": SYM, "side": "SELL",
                                "orderType": "STOP_MARKET", "quantity": "1", "triggerPrice": "50",
                                "algoStatus": "NEW"}
    report = await rig.engine.reconcile()
    assert rig.venue.algos[orphan]["algoStatus"] == "CANCELED"
    assert rig.venue.algos["my-manual-order"]["algoStatus"] == "NEW"
    assert report["foreign"] == [SYM]


async def test_other_installation_blocks_new_entries(make_rig):
    rig = await make_rig("live")
    cid = client_id("ffff0000", "other", "S", 1)
    rig.venue.algos[cid] = {"algoId": 1, "clientAlgoId": cid, "symbol": "OTHERUSDT", "side": "SELL",
                            "orderType": "STOP_MARKET", "quantity": "1", "triggerPrice": "1",
                            "algoStatus": "NEW"}
    await rig.engine.reconcile()
    assert rig.engine.foreign_instance and not rig.desk.gate("LIVE")[0]
    assert rig.venue.algos[cid]["algoStatus"] == "NEW"
    assert "another NEELDESK" in (await rig.engine.arm(plan())).reason


async def test_position_closed_outside_the_engine_is_noticed(make_rig):
    rig = await make_rig("live")
    await rig.engine.arm(plan())
    held = rig.venue.pos[SYM][0]
    rig.venue._fill(SYM, "SELL", held, D("99"), 999, "liquidation-autoclose")
    await rig.engine.tick()
    assert (await rig.trade())["state"] == "CLOSED"
    assert await rig.stops() == []


# ---- kill switch ---------------------------------------------------------------------------------
async def test_kill_switch_closes_everything_and_turns_live_off(rig):
    await rig.engine.arm(plan())
    status = await rig.desk.kill_switch("test")
    assert status == "FLAT_VERIFIED"
    assert await rig.positions() == {} and await rig.stops() == []
    assert rig.desk.switches["live"] is False
    assert not rig.desk.gate(rig.engine.book)[0]
    assert (await rig.engine.arm(plan(plan_id="p2"))).state == "REJECTED"


async def test_kill_switch_cancels_armed_plans(rig):
    await rig.engine.arm(plan(trigger={"type": "STOP_ENTRY", "timeframe": "15m", "price": 101},
                              entry_zone=[100.9, 101.3]))
    await rig.desk.kill_switch("test")
    assert (await rig.trade())["state"] == "INVALIDATED"


async def test_kill_switch_resumes_after_restart(make_rig):
    rig = await make_rig("live")
    await rig.engine.arm(plan())
    rig.venue.inject("POST /fapi/v1/order", *[(400, -1001, "down")] * 40)
    assert await rig.desk.kill_switch("test") == "FAILED_PROTECTED"
    assert len(await rig.stops()) == 1
    with pytest.raises(Exception):
        await rig.desk.reset_kill()
    rig.venue.fail.clear()
    again = await rig.restart()
    assert again.desk.kill["active"]
    await again.desk.tick()
    assert again.desk.kill["status"] == "FLAT_VERIFIED" and rig.venue.pos == {}
    await again.desk.reset_kill()
    assert not again.desk.kill["active"] and again.desk.switches["live"] is False


async def test_kill_switch_reports_failed_unprotected(make_rig):
    rig = await make_rig("live")
    t = await rig.engine.arm(plan())
    rig.venue.algos[t.stop_cid]["algoStatus"] = "CANCELED"
    rig.venue.inject("POST /fapi/v1/order", *[(400, -1001, "down")] * 80)
    rig.venue.inject("POST /fapi/v1/algoOrder", *[(400, -1001, "down")] * 80)
    assert await rig.desk.kill_switch("test") == "FAILED_UNPROTECTED"
    assert any(level == "CRITICAL" for level, _ in rig.alerts)
