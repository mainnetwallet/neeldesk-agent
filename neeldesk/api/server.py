"""FastAPI app: JSON API, live push over a WebSocket, the built dashboard, and the local stop endpoint."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..config import ROOT
from ..domain import LIVE, PAPER
from ..store import dumps
from ..trading.desk import SwitchRefused
from ..util import D, new_id, now_ms
from . import views
from .security import Auth

log = logging.getLogger(__name__)
COOKIE = "nd_session"
DIST = ROOT / "web" / "dist"

# Runtime-editable settings: (type, needs re-authentication). Everything else is .env only.
EDITABLE = {
    "exec_max_spread_bps": (float, True), "data_max_age_s": (float, True), "margin_buffer_pct": (float, True),
    "stop_working_type": (str, True), "stop_place_retries": (int, True), "pm_reject_averaging_down": (bool, True),
    "scanner_top_n": (int, False), "meeting_deadline_s": (int, False), "min_quote_volume": (float, False),
    "max_spread_bps": (float, False), "paper_pessimistic_slippage_bps": (float, False),
    "ai_cost_alert_usd": (float, False), "display_tz": (str, False),
}
CHOICES = {"stop_working_type": {"MARK_PRICE", "CONTRACT_PRICE"}}
LIVE_ACK = "I understand there is no loss limit and my whole balance is at risk"


class Login(BaseModel):
    user: str
    password: str


class Reauth(BaseModel):
    password: str


class SwitchBody(BaseModel):
    book: str
    on: bool
    ack: str = ""


class ModeBody(BaseModel):
    mode: str


class PauseBody(BaseModel):
    paused: bool


class SettingsBody(BaseModel):
    changes: dict


class ManageBody(BaseModel):
    action: str
    stop: float | None = None
    close_pct: float | None = None
    reason: str = ""


class PlaybookPropose(BaseModel):
    rules: str
    rationale: str = ""
    supporting_trade_ids: list[str] = []


class PlaybookId(BaseModel):
    id: str


class BacktestBody(BaseModel):
    start: str
    end: str
    top_n: int = 10


def create_api(app, auth: Auth, stop_event: asyncio.Event | None = None, control_token: str = "") -> FastAPI:
    api = FastAPI(title="NEELDESK", docs_url=None, redoc_url=None, openapi_url=None)
    api.state.core = app
    api.state.auth = auth

    # ---- helpers ---------------------------------------------------------------------------------
    LOOPBACK = ("127.0.0.1", "::1")

    def client_ip(request: Request) -> str:
        """The peer address. Behind a reverse proxy on this machine (Caddy) the peer is loopback for everyone, so the
        login limiter would lock all users together; there the proxy's X-Forwarded-For (last hop, appended by the
        proxy) is used. Only a loopback peer is believed, so a remote client cannot spoof it."""
        peer = request.client.host if request.client else "?"
        if peer in LOOPBACK:
            fwd = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
            if fwd:
                return fwd
        return peer

    def local_control(request: Request) -> bool:
        """/_control/* is for the CLI on this machine: loopback peer, no proxy header, and the secret token."""
        peer = request.client.host if request.client else "?"
        token = request.headers.get("x-control-token", "")
        return (peer in LOOPBACK and "x-forwarded-for" not in request.headers and "forwarded" not in request.headers
                and bool(control_token) and hmac.compare_digest(token, control_token))

    def session(request: Request):
        s = auth.get(request.cookies.get(COOKIE))
        if not s:
            raise HTTPException(401, "login required")
        return s

    def mutating(request: Request, s=Depends(session)):
        """Cookie is SameSite=Strict; on top, mutations need a custom header, the CSRF token and a same-origin Origin."""
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1] != request.headers.get("host"):
            raise HTTPException(403, "cross-origin request refused")
        if request.headers.get("x-requested-with") != "neeldesk" or \
                not hmac.compare_digest(request.headers.get("x-csrf-token", ""), s.csrf):
            raise HTTPException(403, "missing CSRF token")
        return s

    def need_fresh(s) -> None:
        if not auth.fresh(s):
            raise HTTPException(428, "re-authentication required")

    def ok(**extra) -> dict:
        return {"ok": True, **extra}

    def jsonable(data):
        return JSONResponse(json.loads(dumps(data)))

    # ---- auth ------------------------------------------------------------------------------------
    @api.get("/api/health")
    async def health():
        d = app.desk
        try:
            await app.store.get("kv", "instance")
            db = True
        except Exception:
            db = False
        age = app.market.age_s("BTCUSDT")
        return {"ok": db, "ts": now_ms(), "db": db, "feed_connected": app.feed.connected,
                "feed_age_s": None if age == float("inf") else round(age, 1),
                "kill": d.kill.get("status") or "off", "live_on": d.switches["live"],
                "reconciled": d.reconciled, "uptime_s": int((now_ms() - app.started_ms) / 1000)}

    @api.get("/api/auth/state")
    async def auth_state(request: Request):
        s = auth.get(request.cookies.get(COOKIE))
        return {"configured": auth.configured, "authenticated": bool(s), "csrf": s.csrf if s else None,
                "fresh": bool(s and auth.fresh(s)), "locked_s": auth.locked_for(client_ip(request)),
                "user": s.user if s else None}

    @api.post("/api/auth/login")
    async def login(body: Login, request: Request, response: Response):
        ip = client_ip(request)
        wait = auth.locked_for(ip)
        if wait:
            raise HTTPException(429, f"too many attempts; try again in {wait} s")
        token = auth.login(ip, body.user, body.password)
        if not token:
            await asyncio.sleep(0.5)
            raise HTTPException(401, "wrong user or password")
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=app.s.cookie_secure,
                            max_age=app.s.session_hours * 3600, path="/")
        return {"ok": True, "csrf": auth.sessions[token].csrf}

    @api.post("/api/auth/logout")
    async def logout(request: Request, response: Response):
        auth.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/")
        return ok()

    @api.post("/api/auth/reauth")
    async def reauth(body: Reauth, request: Request, s=Depends(mutating)):
        if not auth.reauth(client_ip(request), request.cookies.get(COOKIE), body.password):
            wait = auth.locked_for(client_ip(request))
            raise HTTPException(429 if wait else 401, "wrong password" if not wait else f"locked for {wait} s")
        return ok()

    # ---- reads -----------------------------------------------------------------------------------
    @api.get("/api/snapshot")
    async def snapshot(s=Depends(session)):
        return jsonable(await views.snapshot(app))

    @api.get("/api/symbol/{symbol}")
    async def symbol(symbol: str, tf: str = "15m", s=Depends(session)):
        symbol = symbol.upper()
        if symbol not in app.market.symbols:
            raise HTTPException(404, "unknown symbol")
        if tf not in ("1m", "5m", "15m", "1h", "4h", "1d"):
            raise HTTPException(400, "bad timeframe")
        data = views.symbol_view(app, symbol, tf)
        data["markers"] = await views.markers(app, symbol)
        return jsonable(data)

    @api.get("/api/scanner")
    async def scanner(s=Depends(session)):
        return jsonable({"ts": app.scanner.ts, "universe": app.universe, "rows": app.scanner.rows[:60],
                         "held": sorted(app.held_symbols())})

    @api.get("/api/meetings")
    async def meetings(s=Depends(session)):
        return jsonable(await views.meetings_summary(app, 100))

    @api.get("/api/meetings/{decision_id}")
    async def meeting(decision_id: str, s=Depends(session)):
        doc = await app.store.get("meetings", decision_id)
        if not doc:
            raise HTTPException(404, "no such meeting")
        return jsonable(doc)

    @api.get("/api/journal")
    async def journal(book: str = "", limit: int = 200, s=Depends(session)):
        rows = []
        for b in ([book] if book in (PAPER, LIVE) else [PAPER, LIVE]):
            rows += await app.store.find("trades", {"book": b}, limit=min(limit, 500))
        rows.sort(key=lambda t: t.get("created_ms", 0), reverse=True)
        keep = ("id", "book", "symbol", "direction", "setup", "state", "protection", "created_ms", "opened_ms",
                "closed_ms", "reason", "entry_avg", "exit_avg", "net", "net_pess", "net_opt", "fees", "funding",
                "realized", "r", "decision_id")
        return jsonable([{k: t.get(k) for k in keep} for t in rows[:limit]])

    @api.get("/api/journal/{trade_id}")
    async def journal_item(trade_id: str, s=Depends(session)):
        trade = await app.store.get("trades", trade_id)
        if not trade:
            raise HTTPException(404, "no such trade")
        return jsonable({"trade": trade, "review": await app.store.get("reviews", trade_id),
                         "meeting": await app.store.get("meetings", trade.get("decision_id", "-")),
                         "events": await app.store.find("events", {"trade_id": trade_id}, limit=200)})

    @api.get("/api/fills")
    async def fills(book: str = "", limit: int = 100, s=Depends(session)):
        out = []
        for b in ([book] if book in (PAPER, LIVE) else [PAPER, LIVE]):
            for t in await app.store.find("trades", {"book": b}, limit=200):
                for f in t.get("fills", []):
                    out.append({"ts": f["ts"], "book": b, "symbol": t["symbol"], "side": f["side"], "qty": f["qty"],
                                "price": f["price"], "fee": f.get("fee", "0"), "trade_id": t["id"], "setup": t["setup"]})
        out.sort(key=lambda f: f["ts"], reverse=True)
        return jsonable(out[:min(limit, 500)])

    @api.get("/api/logs")
    async def logs(level: str = "", limit: int = 200, s=Depends(session)):
        where = {"level": level} if level in ("INFO", "WARNING", "CRITICAL", "TRADE") else None
        rows = await app.store.find("events", where, limit=min(limit, 1000))
        return jsonable([{k: e.get(k) for k in ("ts", "level", "kind", "book", "symbol", "message", "trade_id")}
                         for e in rows])

    @api.get("/api/performance")
    async def performance(s=Depends(session)):
        return jsonable(await views.cached(app, "performance", 15, lambda: views.performance(app)))

    @api.get("/api/live-evidence")
    async def evidence(s=Depends(session)):
        """What the LIVE dialog shows: how much PAPER evidence exists."""
        trades = await views.closed_trades(app.store, PAPER, 5000)
        from ..stats import trade_stats
        st = trade_stats(trades)
        return jsonable({"closed_trades": len(trades), "sample_size_ok": len(trades) >= MIN_SUPPORT, "stats": st,
                         "expectancy_r": st["expectancy_r"], "net": st["net"], "ack": LIVE_ACK,
                         "blocker": app.desk.live_blocker()})

    @api.get("/api/settings")
    async def get_settings(s=Depends(session)):
        out = {}
        for name, (_t, protect) in EDITABLE.items():
            out[name] = {"value": getattr(app.s, name), "protection": protect}
        return jsonable({"editable": out, "overrides": app.s.overrides(), "env": app.s.neeldesk_env,
                         "allow_live": app.s.allow_live, "has_keys": app.has_keys,
                         "telegram": app.telegram.enabled, "news": app.s.news_provider,
                         "preflight": app.desk.preflight, "config_hash": app.desk.config_hash[:12],
                         "choices": {k: sorted(v) for k, v in CHOICES.items()}})

    @api.get("/api/playbook")
    async def playbook(s=Depends(session)):
        rows = await app.store.find("playbook", limit=100)
        reviews = await app.store.find("reviews", limit=60)
        lessons = [{"trade_id": r["trade_id"], "symbol": r["symbol"], "ts": r["ts"], "setup": r.get("setup"),
                    "r": r.get("r"), "what_happened": r.get("what_happened"), "thesis_held": r.get("thesis_held"),
                    "observations": r.get("observations", [])} for r in reviews]
        return jsonable({"versions": sorted(rows, key=lambda r: r["version"], reverse=True), "lessons": lessons,
                         "min_support": MIN_SUPPORT})

    @api.get("/api/backtests")
    async def backtests(s=Depends(session)):
        return jsonable(await app.store.find("backtests", limit=20))

    # ---- controls --------------------------------------------------------------------------------
    @api.post("/api/switch")
    async def switch(body: SwitchBody, s=Depends(mutating)):
        if body.book not in (PAPER, LIVE):
            raise HTTPException(400, "unknown book")
        if body.book == LIVE and body.on:
            need_fresh(s)
            if body.ack != LIVE_ACK:
                raise HTTPException(400, "the risk acknowledgement is required")
        try:
            await app.desk.set_switch(body.book, body.on)
        except SwitchRefused as exc:
            raise HTTPException(409, str(exc))
        return ok(switches=app.desk.switches)

    @api.post("/api/mode")
    async def mode(body: ModeBody, s=Depends(mutating)):
        try:
            await app.desk.set_mode(body.mode)
        except SwitchRefused as exc:
            raise HTTPException(400, str(exc))
        return ok(switches=app.desk.switches)

    @api.post("/api/pause")
    async def pause(body: PauseBody, s=Depends(mutating)):
        await app.desk.set_paused(body.paused)
        return ok(switches=app.desk.switches)

    @api.post("/api/kill")
    async def kill(s=Depends(mutating)):
        status = await app.desk.kill_switch("dashboard")
        return ok(status=status)

    @api.post("/api/kill/reset")
    async def kill_reset(s=Depends(mutating)):
        need_fresh(s)
        try:
            await app.desk.reset_kill()
        except SwitchRefused as exc:
            raise HTTPException(409, str(exc))
        return ok()

    @api.post("/api/close-all-live")
    async def close_all(s=Depends(mutating)):
        if LIVE not in app.desk.engines:
            raise HTTPException(409, "LIVE is not configured")
        await app.desk.close_all_live()
        return ok()

    @api.post("/api/trade/{trade_id}/close")
    async def close_trade(trade_id: str, s=Depends(mutating)):
        for engine in app.desk.engines.values():
            if trade_id in engine.trades:
                await engine.close(trade_id, "closed from the dashboard")
                return ok()
        raise HTTPException(404, "no such active trade")

    @api.post("/api/trade/{trade_id}/manage")
    async def manage_trade(trade_id: str, body: ManageBody, s=Depends(mutating)):
        for engine in app.desk.engines.values():
            if trade_id in engine.trades:
                result = await engine.manage(trade_id, body.action, stop=body.stop, close_pct=body.close_pct,
                                             reason=body.reason or "dashboard")
                return ok(result=result)
        raise HTTPException(404, "no such active trade")

    @api.post("/api/settings")
    async def change_settings(body: SettingsBody, s=Depends(mutating)):
        unknown = [k for k in body.changes if k not in EDITABLE]
        if unknown:
            raise HTTPException(400, f"not editable here: {', '.join(unknown)} (change .env and restart)")
        if any(EDITABLE[k][1] for k in body.changes):
            need_fresh(s)
        converted = {}
        for key, raw in body.changes.items():
            kind = EDITABLE[key][0]
            try:
                value = (str(raw).lower() in ("1", "true", "yes", "on")) if kind is bool else kind(raw)
            except (TypeError, ValueError):
                raise HTTPException(400, f"bad value for {key}")
            if key in CHOICES and value not in CHOICES[key]:
                raise HTTPException(400, f"{key} must be one of {sorted(CHOICES[key])}")
            if kind in (int, float) and value < 0:
                raise HTTPException(400, f"{key} must not be negative")
            converted[key] = value
        stored = await app.store.get("kv", "runtime_settings") or {}
        stored.update(converted)
        await app.store.put("kv", "runtime_settings", stored)
        for key, value in converted.items():
            setattr(app.s, key, value)
        await app.desk.log("WARNING", "SETTINGS", "settings changed from the dashboard: " + json.dumps(converted))
        return ok(config_hash=app.desk.config_hash[:12], problem=app.desk.preflight_problem(require_fresh=True))

    @api.post("/api/preflight")
    async def run_preflight(s=Depends(mutating)):
        from ..ops.preflight import run_preflight as run
        report = await run(app.s, app.store, desk=app.desk, quiet=True)
        return jsonable(report)

    @api.post("/api/playbook/propose")
    async def propose(body: PlaybookPropose, s=Depends(mutating)):
        support = set(body.supporting_trade_ids)
        closed = {t["id"] for t in await views.closed_trades(app.store, PAPER, 5000)} | \
                 {t["id"] for t in await views.closed_trades(app.store, LIVE, 5000)}
        valid = support & closed
        if len(valid) < MIN_SUPPORT:
            raise HTTPException(409, f"a rule change needs at least {MIN_SUPPORT} supporting closed trades; "
                                     f"{len(valid)} valid given")
        rows = await app.store.find("playbook", limit=200)
        version = max([r["version"] for r in rows] + [0]) + 1
        for r in rows:
            if r["status"] == "CHALLENGER":
                await app.store.put("playbook", r["id"], {**r, "status": "ARCHIVED"}, ts=r["ts"])
        doc = {"id": f"pb{version}", "version": version, "ts": now_ms(), "status": "CHALLENGER",
               "rules": body.rules.strip(), "rationale": body.rationale, "support": sorted(valid)}
        await app.store.put("playbook", doc["id"], doc, ts=doc["ts"])
        return ok(id=doc["id"])

    async def _activate(pid: str, verb: str):
        rows = await app.store.find("playbook", limit=200)
        target = next((r for r in rows if r["id"] == pid), None)
        if not target:
            raise HTTPException(404, "no such playbook version")
        if verb == "promote" and target["status"] != "CHALLENGER":
            raise HTTPException(409, "only the challenger can be promoted")
        for r in rows:
            if r["status"] == "ACTIVE" and r["id"] != pid:
                await app.store.put("playbook", r["id"], {**r, "status": "ARCHIVED"}, ts=r["ts"])
        await app.store.put("playbook", pid, {**target, "status": "ACTIVE", "activated_ms": now_ms()}, ts=target["ts"])
        await app.desk.log("INFO", "PLAYBOOK", f"playbook version {target['version']} is now active ({verb})")

    @api.post("/api/playbook/promote")
    async def promote(body: PlaybookId, s=Depends(mutating)):
        need_fresh(s)
        await _activate(body.id, "promote")
        return ok()

    @api.post("/api/playbook/rollback")
    async def rollback(body: PlaybookId, s=Depends(mutating)):
        need_fresh(s)
        await _activate(body.id, "rollback")
        return ok()

    @api.post("/api/backtest/run")
    async def backtest(body: BacktestBody, s=Depends(mutating)):
        from ..backtest.job import run_backtest
        job_id = new_id("bt")

        async def job():
            try:
                await run_backtest(app.s, app.store, body.start, body.end, top_n=body.top_n, job_id=job_id)
            except Exception as exc:
                log.warning("backtest failed: %s", exc)
                await app.store.put("backtests", job_id, {"id": job_id, "ts": now_ms(), "status": "FAILED",
                                                          "error": f"{type(exc).__name__}: {exc}"}, ts=now_ms())

        await app.store.put("backtests", job_id, {"id": job_id, "ts": now_ms(), "status": "RUNNING",
                                                  "start": body.start, "end": body.end}, ts=now_ms())
        app.spawn(job(), "backtest")
        return ok(id=job_id)

    # ---- live push -------------------------------------------------------------------------------
    clients: dict[WebSocket, str] = {}
    state = {"task": None}

    async def pump():
        while clients:
            try:
                base = json.loads(dumps(await views.snapshot(app)))
                error = None
            except Exception as exc:
                base, error = {}, f"{type(exc).__name__}: {exc}"
            for ws, symbol in list(clients.items()):
                try:
                    if error:
                        await ws.send_text(json.dumps({"error": error}))
                    else:
                        await ws.send_text(json.dumps({**base, "market": json.loads(dumps(views.market_view(app, symbol)))}))
                except Exception:
                    clients.pop(ws, None)
            await asyncio.sleep(1)
        state["task"] = None

    @api.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        origin = ws.headers.get("origin")
        if not auth.get(ws.cookies.get(COOKIE)) or (origin and origin.split("://", 1)[-1] != ws.headers.get("host")):
            await ws.close(code=4401)
            return
        await ws.accept()
        clients[ws] = "BTCUSDT"
        if state["task"] is None:
            state["task"] = asyncio.create_task(pump())
        try:
            while True:
                try:
                    wanted = str(json.loads(await ws.receive_text()).get("symbol", "")).upper()
                except ValueError:
                    continue
                if wanted in app.market.symbols:
                    clients[ws] = wanted
        except WebSocketDisconnect:
            pass
        finally:
            clients.pop(ws, None)

    # ---- local stop ------------------------------------------------------------------------------
    @api.post("/_control/stop")
    async def control_stop(request: Request):
        if not local_control(request):
            raise HTTPException(403, "forbidden")
        if stop_event:
            stop_event.set()
        return ok()

    @api.post("/_control/kill")
    async def control_kill(request: Request):
        if not local_control(request):
            raise HTTPException(403, "forbidden")
        return ok(status=await app.desk.kill_switch("cli"))

    # ---- the built dashboard -----------------------------------------------------------------------
    if (DIST / "index.html").exists():
        api.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

        @api.get("/{path:path}")
        async def spa(path: str):
            if path.startswith(("api/", "_control/")):
                raise HTTPException(404)
            candidate = (DIST / path).resolve()
            if path and candidate.is_file() and DIST.resolve() in candidate.parents:
                return FileResponse(candidate)
            return FileResponse(DIST / "index.html")
    else:
        @api.get("/")
        async def not_built():
            return Response("NEELDESK API is running. The dashboard is not built: run `neeldesk setup`.",
                            media_type="text/plain")

    return api


MIN_SUPPORT = 30
__all__ = ["create_api", "EDITABLE", "LIVE_ACK", "Path"]
