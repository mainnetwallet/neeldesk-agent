import pytest

from fakes import SYM, plan, settings
from neeldesk.config import config_hash
from neeldesk.net import guard
from neeldesk.net.rest import BinanceClient, ReadOnlyViolation
from neeldesk.net.ws import build_urls, category
from neeldesk.store import Conflict, MemoryStore
from neeldesk.trading.desk import Desk, SwitchRefused
from neeldesk.util import now_ms


async def test_fresh_start_is_paper_only(make_rig):
    desk = Desk(MemoryStore(), settings())
    await desk.load()
    assert desk.switches["paper"] is True and desk.switches["live"] is False


async def test_live_needs_allow_live_and_fresh_preflight(make_rig):
    rig = await make_rig("live", s=settings(allow_live=False))
    assert rig.desk.switches["live"] is False  # saved "on" comes back off without ALLOW_LIVE
    with pytest.raises(SwitchRefused, match="ALLOW_LIVE"):
        await rig.desk.set_switch("LIVE", True)

    rig = await make_rig("live")
    await rig.desk.set_switch("LIVE", False)
    rig.desk.preflight = {}
    with pytest.raises(SwitchRefused, match="preflight"):
        await rig.desk.set_switch("LIVE", True)
    rig.desk.preflight = {"ts": now_ms() - 25 * 3_600_000, "passed": True, "config_hash": rig.desk.config_hash}
    with pytest.raises(SwitchRefused, match="24 hours"):
        await rig.desk.set_switch("LIVE", True)


async def test_config_change_invalidates_preflight_and_blocks_entries(make_rig):
    rig = await make_rig("live")
    assert rig.desk.gate("LIVE")[0]
    changed = settings(exec_max_spread_bps=99)
    assert config_hash(changed) != config_hash(rig.s)
    assert config_hash(settings(binance_api_key="another-key-000")) != config_hash(rig.s)
    again = await make_rig("live", store=rig.store, market=rig.market, s=changed, venue=rig.venue)
    ok, why = again.desk.gate("LIVE")
    assert not ok and "changed" in why
    assert (await again.engine.arm(plan())).state == "REJECTED"


async def test_allow_live_removed_keeps_positions_managed(make_rig):
    rig = await make_rig("live")
    await rig.engine.arm(plan())
    again = await make_rig("live", store=rig.store, market=rig.market, s=settings(allow_live=False),
                           venue=rig.venue)
    assert again.desk.switches["live"] is False and not again.desk.gate("LIVE")[0]
    assert len(await again.stops()) == 1 and (await again.trade())["protection"] == "PROTECTED"


async def test_switching_live_off_leaves_positions_with_exchange_stops(make_rig):
    rig = await make_rig("live")
    await rig.engine.arm(plan())
    await rig.desk.set_switch("LIVE", False)
    assert len(await rig.stops()) == 1 and (await rig.trade())["state"] == "OPEN"
    await rig.price("94")
    assert (await rig.trade())["state"] == "CLOSED"


async def test_switch_state_is_restored(make_rig):
    rig = await make_rig("live")
    again = await rig.restart()
    assert again.desk.switches["live"] is True


async def test_no_entry_before_reconciliation(make_rig):
    rig = await make_rig("paper")
    rig.desk.reconciled["PAPER"] = False
    t = await rig.engine.arm(plan())
    assert t.state == "REJECTED" and "reconciliation" in t.reason


async def test_mirror_logs_divergence_and_books_are_independent(make_rig):
    from neeldesk.trading.engine import BookEngine
    from neeldesk.trading.paper import PaperExecutor

    rig = await make_rig("live")
    paper = PaperExecutor(rig.store, rig.market, rig.s)
    await paper.load()
    rig.desk.add_engine(BookEngine("PAPER", paper, rig.market, rig.store, rig.s, "abcd1234"))
    await rig.desk.set_switch("PAPER", True)
    await rig.desk.reconcile()
    rig.venue.inject("POST /fapi/v1/order", (400, -4164, "filter failure"))
    result = await rig.desk.apply_plan(plan())
    assert result["LIVE"].state == "REJECTED" and result["PAPER"].state == "OPEN"
    assert await rig.store.find("divergences")


async def test_database_allows_one_active_trade_per_symbol():
    store = MemoryStore()
    await store.put("trades", "a", {"book": "PAPER", "symbol": SYM, "active": True})
    with pytest.raises(Conflict):
        await store.put("trades", "b", {"book": "PAPER", "symbol": SYM, "active": True})
    await store.put("trades", "c", {"book": "LIVE", "symbol": SYM, "active": True})


# ---- host guard ----------------------------------------------------------------------------------
BYPASS = [
    "http://demo-fapi.binance.com", "https://fapi.binance.com", "https://FAPI.binance.com",
    "https://fapi.binance.com.", "https://demo-fapi.binance.com.evil.io", "https://evil.io/demo-fapi.binance.com",
    "https://demo-fapi.binance.com@fapi.binance.com", "https://user:pw@demo-fapi.binance.com",
    "https://demo-fapi.binance.com:8443", "https://demo-fapi.binance.com\\@evil.io", "https://1.2.3.4",
    "https://demo-fapi.binance.com%2F@fapi.binance.com", "https://", "",
]


@pytest.mark.parametrize("url", BYPASS)
def test_guard_refuses_bypass_attempts_in_demo(url):
    with pytest.raises(guard.GuardError):
        guard.check_rest("demo", "POST", url + "/fapi/v1/order")


@pytest.mark.parametrize("env", ["demo", "testnet"])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_no_state_change_reaches_mainnet_outside_prod(env, method):
    for host in ("fapi.binance.com", "api.binance.com", "papi.binance.com", "FAPI.BINANCE.COM."):
        with pytest.raises(guard.MainnetOrderBlocked):
            guard.check_rest(env, method, f"https://{host}/fapi/v1/order")


@pytest.mark.parametrize("env,url", [("demo", "https://fapi.binance.com"), ("prod", "https://demo-fapi.binance.com"),
                                     ("prod", "https://my-proxy.example.com")])
def test_env_url_override_must_match(env, url):
    with pytest.raises(guard.GuardError):
        BinanceClient(env, url)
    with pytest.raises(guard.GuardError):
        BinanceClient(env, settings(neeldesk_env=env, binance_rest_url=url).binance_rest_url)


def test_guard_websocket_and_allowed_hosts():
    guard.check_ws("prod", "wss://fstream.binance.com/market/stream?streams=a@aggTrade")
    guard.check_rest("prod", "POST", "https://fapi.binance.com/fapi/v1/order")
    for env, url in [("demo", "wss://fstream.binance.com/x"), ("demo", "ws://demo-fstream.binance.com"),
                     ("prod", "wss://fstream.binancefuture.com")]:
        with pytest.raises(guard.GuardError):
            guard.check_ws(env, url)
    with pytest.raises(guard.GuardError):
        guard.check_public_data("POST", "https://data.binance.vision/x")


async def test_client_refuses_before_any_request_leaves():
    sent = []
    import httpx

    transport = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))
    client = BinanceClient("demo", "https://demo-fapi.binance.com", transport=transport)
    with pytest.raises(guard.MainnetOrderBlocked):
        await client.request("POST", "/fapi/v1/order", base="https://fapi.binance.com")
    with pytest.raises(guard.HostNotAllowed):
        await client.api_restrictions()  # mainnet-only endpoint from a demo client
    readonly = BinanceClient("demo", "https://demo-fapi.binance.com", transport=transport, read_only=True)
    with pytest.raises(ReadOnlyViolation):
        await readonly.new_order(symbol=SYM)
    assert sent == []


def test_websocket_categories_never_mix():
    streams = ["btcusdt@depth20@100ms", "btcusdt@bookTicker", "btcusdt@aggTrade", "btcusdt@markPrice@1s",
               "btcusdt@kline_1m", "btcusdt@forceOrder"]
    urls = build_urls("wss://fstream.binance.com", streams)
    assert sorted(c for c, _ in urls) == ["market", "public"]
    for cat, url in urls:
        assert f"/{cat}/stream?streams=" in url
        assert {category(s) for s in url.split("=", 1)[1].split("/")} == {cat}
