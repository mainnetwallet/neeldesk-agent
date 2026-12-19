"""Security checks: secrets never leave .env, the control endpoints are local only, the limiter sees real clients."""
import json
import logging

import httpx

from fakes import SYM
from neeldesk.api.security import Auth, hash_password
from neeldesk.api.server import create_api
from neeldesk.store import dumps
from neeldesk.util import Redactor
from test_app import PASSWORD, Clock, api_client, login, make_app

SECRETS = {
    "binance_api_key": "BKEY-7f3a9c1d5e2b4a60-unique",
    "binance_api_secret": "BSECRET-9d8c7b6a5f4e3d2c-unique",
    "openai_api_key": "sk-OAI-1a2b3c4d5e6f7a8b-unique",
    "telegram_bot_token": "123456:TGTOKEN-abcdefghijklmnop-unique",
    "session_secret": "SESSION-0f1e2d3c4b5a6978-unique",
    "backup_passphrase": "BACKUP-pass-phrase-xyz-unique",
    "news_api_key": "NEWS-key-qwertyuiop-unique",
}
HASH = hash_password(PASSWORD)


async def test_no_secret_reaches_the_database_api_responses_or_model_prompts():
    app, fake, llm = await make_app(**SECRETS, dashboard_password_hash=HASH)
    assert app.agents.request_meeting(SYM, 1)
    await app.agents.meetings[SYM][1]
    await app.snapshot_equity()
    client, _ = await api_client(app)
    await login(client)
    seen = [dumps(app.store.data)]  # every document in the store
    for path in ("/api/snapshot", "/api/settings", "/api/logs", "/api/journal", "/api/fills", "/api/meetings",
                 "/api/performance", "/api/scanner", "/api/playbook", "/api/live-evidence", f"/api/symbol/{SYM}"):
        r = await client.get(path)
        assert r.status_code == 200, (path, r.text)
        seen.append(r.text)
    seen.append(json.dumps([c[2] for c in llm.calls], default=str))  # everything sent to the model
    blob = "\n".join(seen)
    assert SYM in blob and "trades" in blob and len(llm.calls) > 3, "the check must cover real data"
    for name, value in SECRETS.items():
        assert value not in blob, f"{name} leaked"
    assert HASH not in blob, "the password hash leaked"
    assert PASSWORD not in blob


async def test_secrets_are_scrubbed_from_log_lines_and_exception_text(caplog):
    redact = Redactor(list(SECRETS.values()))
    log = logging.getLogger("leaktest")
    log.addFilter(redact)
    with caplog.at_level(logging.INFO):
        log.info("calling with key %s", SECRETS["binance_api_key"])
        try:
            raise RuntimeError("bad signature for " + SECRETS["binance_api_secret"])
        except RuntimeError:
            log.exception("failed")
    text = caplog.text
    assert SECRETS["binance_api_key"] not in text and SECRETS["binance_api_secret"] not in text
    assert "***" in text


async def test_control_endpoints_are_local_token_only_and_refuse_proxied_requests():
    app, *_ = await make_app()
    stopped = []

    class Ev:
        def set(self):
            stopped.append(1)

    api = create_api(app, Auth("admin", HASH, clock=Clock()), stop_event=Ev(), control_token="tok-123")

    def client(host):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=api, client=(host, 5000)), base_url="http://test")

    good = {"X-Control-Token": "tok-123"}
    assert (await client("127.0.0.1").post("/_control/stop")).status_code == 403            # no token
    assert (await client("127.0.0.1").post("/_control/stop", headers={"X-Control-Token": "x"})).status_code == 403
    assert (await client("203.0.113.9").post("/_control/stop", headers=good)).status_code == 403  # not local
    assert (await client("127.0.0.1").post("/_control/stop", headers={**good, "X-Forwarded-For": "203.0.113.9"})
            ).status_code == 403                                                              # came through a proxy
    assert (await client("127.0.0.1").post("/_control/kill", headers={**good, "Forwarded": "for=1.2.3.4"})
            ).status_code == 403
    assert not stopped
    assert (await client("127.0.0.1").post("/_control/stop", headers=good)).status_code == 200 and stopped
    api2 = create_api(app, Auth("admin", HASH, clock=Clock()), control_token="")
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=api2, client=("127.0.0.1", 1)), base_url="http://test")
    assert (await c.post("/_control/kill", headers={"X-Control-Token": ""})).status_code == 403  # empty token never matches


async def test_login_lockout_is_per_client_behind_a_local_proxy_and_not_spoofable_remotely():
    app, *_ = await make_app()
    api = create_api(app, Auth("admin", HASH, clock=Clock()))

    def client(peer):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=api, client=(peer, 5000)), base_url="http://test")

    bad = {"user": "admin", "password": "wrong"}
    attacker = client("127.0.0.1")  # the proxy on this machine
    for _ in range(5):
        await attacker.post("/api/auth/login", json=bad, headers={"X-Forwarded-For": "198.51.100.7"})
    assert (await attacker.post("/api/auth/login", json={"user": "admin", "password": PASSWORD},
                                headers={"X-Forwarded-For": "198.51.100.7"})).status_code == 429
    # a different real client behind the same proxy is not locked out
    other = await attacker.post("/api/auth/login", json={"user": "admin", "password": PASSWORD},
                                headers={"X-Forwarded-For": "198.51.100.8"})
    assert other.status_code == 200
    # a remote client cannot pick its own identity with the header
    remote = client("203.0.113.50")
    for i in range(5):
        await remote.post("/api/auth/login", json=bad, headers={"X-Forwarded-For": f"10.0.0.{i}"})
    assert (await remote.post("/api/auth/login", json={"user": "admin", "password": PASSWORD},
                              headers={"X-Forwarded-For": "10.9.9.9"})).status_code == 429
