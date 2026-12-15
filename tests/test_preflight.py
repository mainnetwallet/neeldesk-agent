import httpx

from fake_llm import FakeLLM
from fakes import SYM, FakeBinance, make_market, settings
from neeldesk.config import config_hash
from neeldesk.ops.preflight import run_preflight
from neeldesk.ops.selftest import run_selftest
from neeldesk.store import MemoryStore
from neeldesk.trading.desk import Desk
from neeldesk.util import now_ms


def names(report, status):
    return {c["name"] for c in report["checks"] if c["status"] == status}


async def run(fake=None, store=None, llm=None, **kw):
    market = make_market(SYM, "BTCUSDT", "ETHUSDT")
    fake = fake or FakeBinance(market)
    llm = llm or FakeLLM()
    s = settings(**{"neeldesk_env": "prod", "openai_api_key": "sk-test-000000", **kw})
    store = store or MemoryStore()
    return await run_preflight(s, store, quiet=True, transport=fake.transport(), llm_transport=llm.transport()), s, store, fake


async def test_selftest_passes_on_the_real_engine():
    results = await run_selftest()
    assert results and all(r["ok"] for r in results), [r for r in results if not r["ok"]]


async def test_a_good_setup_passes_and_stores_the_config_hash():
    report, s, store, fake = await run()
    assert report["passed"], [c for c in report["checks"] if c["status"] == "FAIL"]
    saved = await store.get("kv", "preflight")
    assert saved["config_hash"] == config_hash(s) and saved["passed"]
    assert report["ai"]["strict_schema"] and report["ai"]["api"] == "responses"


async def test_preflight_is_read_only_it_never_sends_an_order():
    report, s, store, fake = await run()
    assert not [r for r in fake.requests if r[0] in ("POST", "DELETE", "PUT")]
    assert not fake.orders and not fake.algos


async def test_withdrawal_permission_fails_the_preflight_on_mainnet():
    fake = FakeBinance(make_market(SYM, "BTCUSDT", "ETHUSDT"))
    fake.restrictions["enableWithdrawals"] = True
    report, *_ = await run(fake)
    assert not report["passed"] and "API key permissions" in names(report, "FAIL")


async def test_missing_ip_whitelist_warns_and_hedge_mode_fails():
    fake = FakeBinance(make_market(SYM, "BTCUSDT", "ETHUSDT"))
    fake.restrictions["ipRestrict"] = False
    fake.hedge_mode = True
    report, *_ = await run(fake)
    assert "API key IP whitelist" in names(report, "WARN") and "position mode" in names(report, "FAIL")


async def test_missing_keys_missing_allow_live_and_missing_model_fail():
    report, *_ = await run(binance_api_key="", binance_api_secret="", allow_live=False, openai_api_key="")
    failed = names(report, "FAIL")
    assert {"API key", "ALLOW_LIVE", "AI model"} <= failed and not report["passed"]


async def test_a_model_that_does_not_exist_fails():
    class Missing(FakeLLM):
        async def handle(self, request):
            if request.method == "GET":
                return httpx.Response(404, json={"error": "no such model"})
            return await super().handle(request)

    report, *_ = await run(llm=Missing())
    assert "AI model" in names(report, "FAIL")


async def test_changing_a_hashed_setting_invalidates_the_preflight():
    report, s, store, fake = await run()
    desk = Desk(store, s)
    await desk.load()
    assert desk.preflight_problem(require_fresh=True) == ""
    s.exec_max_spread_bps = 30
    assert "changed" in desk.preflight_problem(require_fresh=True)
    s.exec_max_spread_bps = 15
    desk.preflight["ts"] = now_ms() - 25 * 3_600_000
    assert "24 hours" in desk.preflight_problem(require_fresh=True)
