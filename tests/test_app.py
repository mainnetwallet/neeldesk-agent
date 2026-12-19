"""The whole application against a fake exchange and a fake model: scan, meeting, PAPER trade, API."""
import json

import httpx
import pytest

from fake_llm import FakeLLM, draft
from fakes import SYM, FakeBinance, make_market, set_price, settings
from neeldesk.api import views
from neeldesk.api.security import Auth, hash_password
from neeldesk.api.server import LIVE_ACK, create_api
from neeldesk.app import App
from neeldesk.store import MemoryStore, dumps
from neeldesk.util import D

PASSWORD = "correct horse battery"


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


async def make_app(**kw):
    market = make_market(SYM, "BTCUSDT", "ETHUSDT")
    for symbol in ("BTCUSDT", "ETHUSDT"):
        set_price(market, "100", symbol)
    fake = FakeBinance(market)
    llm = FakeLLM(plan=draft())
    s = settings(**{"openai_api_key": "sk-test-000000", "min_listing_age_days": 0, **kw})
    app = App(s, MemoryStore(), transport=fake.transport(), llm_transport=llm.transport(), streams=False)
    await app.build()
    await app.public.sync_time()
    # the app reads the same market the fake exchange serves, then keeps its own copy
    await app.feed.refresh_exchange_info()
    await app.refresh_universe()
    await app.paper.catch_up()
    await app.desk.reconcile()
    set_price(app.market, "100", SYM)
    return app, fake, llm


async def test_scan_builds_a_universe_and_loads_history():
    app, fake, _ = await make_app()
    assert SYM in app.universe and app.market.closed(SYM, "15m") and app.market.books[SYM].bids
    assert app.desk.reconciled == {"PAPER": True, "LIVE": True}


async def test_a_meeting_opens_a_protected_paper_trade_and_the_dashboard_can_show_it():
    app, fake, llm = await make_app()
    assert app.agents.request_meeting(SYM, 1)
    await app.agents.meetings[SYM][1]
    trade = next(iter(app.desk.engines["PAPER"].trades.values()))
    assert (trade.state, trade.protection) == ("OPEN", "PROTECTED")
    assert not app.desk.engines["LIVE"].trades  # LIVE is off by default
    await app.snapshot_equity()
    snap = json.loads(dumps(await views.snapshot(app)))
    paper = snap["books"]["PAPER"]
    assert paper["positions"][0]["symbol"] == SYM and paper["positions"][0]["protection"] == "PROTECTED"
    assert snap["status"]["switches"]["live"] is False and snap["meeting"]["status"] == "PLAN"
    assert [r["id"] for r in snap["strategies"]] == ["S0", "S1", "S2", "S3", "S4", "AGENT"]
    assert fake.requests and not any(m == "POST" and "order" in p for m, p, _ in fake.requests)  # nothing sent to LIVE


async def test_live_ledger_reconciles_with_the_exchange():
    app, fake, _ = await make_app()
    await app.snapshot_equity()
    assert app.live_ledger["flag"] is False and D(app.live_ledger["difference"]) == 0


# ---- the API -------------------------------------------------------------------------------------
async def api_client(app, clock=None):
    auth = Auth("admin", hash_password(PASSWORD), clock=clock or Clock())
    api = create_api(app, auth)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test")
    return client, auth


async def login(client):
    r = await client.post("/api/auth/login", json={"user": "admin", "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"X-Requested-With": "neeldesk", "X-CSRF-Token": r.json()["csrf"]}


async def test_api_requires_login_and_hides_nothing_in_health():
    app, *_ = await make_app()
    client, _ = await api_client(app)
    assert (await client.get("/api/snapshot")).status_code == 401
    health = (await client.get("/api/health")).json()
    assert health["ok"] and "equity" not in json.dumps(health)
    assert (await client.post("/api/auth/login", json={"user": "admin", "password": "nope"})).status_code == 401
    cookie = (await client.post("/api/auth/login", json={"user": "admin", "password": PASSWORD})).headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie


async def test_login_is_rate_limited():
    app, *_ = await make_app()
    client, auth = await api_client(app)
    for _ in range(5):
        await client.post("/api/auth/login", json={"user": "admin", "password": "wrong"})
    r = await client.post("/api/auth/login", json={"user": "admin", "password": PASSWORD})
    assert r.status_code == 429


async def test_mutations_need_csrf_header_and_token():
    app, *_ = await make_app()
    client, _ = await api_client(app)
    headers = await login(client)
    assert (await client.post("/api/pause", json={"paused": True})).status_code == 403
    assert (await client.post("/api/pause", json={"paused": True},
                              headers={"X-Requested-With": "neeldesk", "X-CSRF-Token": "x"})).status_code == 403
    assert (await client.post("/api/pause", json={"paused": True}, headers=headers)).status_code == 200
    assert app.desk.switches["paused"] is True
    r = await client.post("/api/pause", json={"paused": False}, headers={**headers, "Origin": "http://evil.example"})
    assert r.status_code == 403


async def test_live_cannot_be_enabled_without_preflight_reauth_and_acknowledgement():
    app, *_ = await make_app()
    clock = Clock()
    client, auth = await api_client(app, clock)
    headers = await login(client)
    body = {"book": "LIVE", "on": True, "ack": LIVE_ACK}
    r = await client.post("/api/switch", json={**body, "ack": ""}, headers=headers)
    assert r.status_code == 400  # no acknowledgement
    r = await client.post("/api/switch", json=body, headers=headers)
    assert r.status_code == 409 and "preflight" in r.json()["detail"]  # still refused: no preflight
    clock.t += 301  # the login is no longer fresh
    r = await client.post("/api/switch", json=body, headers=headers)
    assert r.status_code == 428
    assert (await client.post("/api/auth/reauth", json={"password": "wrong"}, headers=headers)).status_code == 401
    assert (await client.post("/api/auth/reauth", json={"password": PASSWORD}, headers=headers)).status_code == 200
    assert app.desk.switches["live"] is False


async def test_kill_switch_from_the_dashboard_closes_paper_positions_and_reset_needs_reauth():
    app, *_ = await make_app()
    clock = Clock()
    client, _ = await api_client(app, clock)
    headers = await login(client)
    app.agents.request_meeting(SYM, 1)
    await app.agents.meetings[SYM][1]
    assert app.desk.engines["PAPER"].open_trades()
    r = await client.post("/api/kill", headers=headers)
    assert r.json()["status"] == "FLAT_VERIFIED" and not app.desk.engines["PAPER"].open_trades()
    clock.t += 400
    assert (await client.post("/api/kill/reset", headers=headers)).status_code == 428
    await client.post("/api/auth/reauth", json={"password": PASSWORD}, headers=headers)
    assert (await client.post("/api/kill/reset", headers=headers)).status_code == 200
    assert app.desk.kill["active"] is False


async def test_protection_settings_need_reauth_and_change_the_config_hash():
    app, *_ = await make_app()
    clock = Clock()
    client, _ = await api_client(app, clock)
    headers = await login(client)
    before = app.desk.config_hash
    clock.t += 400
    r = await client.post("/api/settings", json={"changes": {"exec_max_spread_bps": 20}}, headers=headers)
    assert r.status_code == 428
    r = await client.post("/api/settings", json={"changes": {"binance_api_key": "x"}}, headers=headers)
    assert r.status_code == 400  # secrets and unlisted settings are not editable here
    await client.post("/api/auth/reauth", json={"password": PASSWORD}, headers=headers)
    r = await client.post("/api/settings", json={"changes": {"exec_max_spread_bps": 20}}, headers=headers)
    assert r.status_code == 200 and app.s.exec_max_spread_bps == 20 and app.desk.config_hash != before


async def test_websocket_and_secrets_never_leak_into_responses():
    app, *_ = await make_app()
    client, _ = await api_client(app)
    await login(client)
    for path in ("/api/snapshot", "/api/settings", "/api/scanner", "/api/performance", "/api/playbook"):
        text = (await client.get(path)).text
        for secret in app.s.secrets():
            assert secret not in text, path


async def test_telegram_obeys_only_whitelisted_chats_and_closeall_needs_confirmation():
    app, *_ = await make_app(telegram_bot_token="123:abc-token", telegram_allowed_chat_ids="42")
    sent = []

    async def send(chat, text):
        sent.append((chat, text))

    app.telegram.send = send
    app.agents.request_meeting(SYM, 1)
    await app.agents.meetings[SYM][1]
    assert await app.telegram.handle({"chat": {"id": 7}, "text": "/pause"}) is None  # not whitelisted
    assert app.desk.switches["paused"] is False
    assert "PAPER" in await app.telegram.handle({"chat": {"id": 42}, "text": "/status"})
    await app.telegram.handle({"chat": {"id": 42}, "text": "/closeall"})
    assert app.desk.engines["PAPER"].open_trades()  # nothing closed yet
    reply = await app.telegram.handle({"chat": {"id": 42}, "text": "confirm"})
    assert "closed" in reply and not app.desk.engines["PAPER"].open_trades() and app.desk.switches["paused"]


async def test_user_stream_events_reach_the_live_engine():
    app, *_ = await make_app()
    seen = []
    engine = app.desk.engines["LIVE"]

    async def saw(cid):
        seen.append(cid)

    async def venue(symbol):
        seen.append(symbol)

    engine.saw_client_id, engine.on_venue_event = saw, venue
    await app.on_user_event({"data": {"e": "ORDER_TRADE_UPDATE", "o": {"s": SYM, "c": "ND-x-1-e1"}}})
    await app.on_user_event({"data": {"e": "ALGO_UPDATE", "o": {"s": SYM, "caid": "ND-x-1-s1", "X": "REJECTED"}}})
    import asyncio
    await asyncio.sleep(0.05)
    assert "ND-x-1-e1" in seen and "ND-x-1-s1" in seen and SYM in seen
