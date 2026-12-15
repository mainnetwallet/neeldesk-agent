"""Preflight: read-only checks, never an order. A pass within 24 hours is required to turn LIVE on."""
from __future__ import annotations

import asyncio
import logging
import sys

from ..ai.llm import LLMClient
from ..config import Settings, config_hash
from ..net import guard
from ..net.rest import BinanceClient
from ..util import D, now_ms
from .selftest import run_selftest

log = logging.getLogger(__name__)
PASS, WARN, FAIL = "PASS", "WARN", "FAIL"


class Report:
    def __init__(self):
        self.checks: list[dict] = []

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.checks.append({"name": name, "status": status, "detail": detail})

    @property
    def passed(self) -> bool:
        return not any(c["status"] == FAIL for c in self.checks)


async def _guarded(report: Report, name: str, coro, *, on_fail: str = FAIL):
    try:
        return await coro
    except Exception as exc:
        report.add(name, on_fail, f"{type(exc).__name__}: {str(exc)[:300]}")
        return None


async def run_preflight(s: Settings, store=None, *, desk=None, quiet: bool = False, transport=None,
                        llm_transport=None) -> dict:
    """Run every check and store the result with a hash of the configuration it was run against."""
    r = Report()
    r.add("python", PASS if sys.version_info[:2] >= (3, 12) else FAIL, sys.version.split()[0])
    try:
        guard.check_env_urls(s.neeldesk_env, s.binance_rest_url, s.binance_ws_url)
        r.add("environment and host guard", PASS, f"NEELDESK_ENV={s.neeldesk_env} {s.binance_rest_url}")
    except Exception as exc:
        r.add("environment and host guard", FAIL, str(exc))
    if s.neeldesk_env != "prod":
        r.add("environment is production", WARN,
              f"NEELDESK_ENV={s.neeldesk_env}: orders go to {s.neeldesk_env}, not to a real-money account")
    r.add("ALLOW_LIVE", PASS if s.allow_live else FAIL,
          "true" if s.allow_live else "ALLOW_LIVE is not true: LIVE cannot be turned on")

    if store is not None:
        try:
            await store.get("kv", "instance")
            r.add("database", PASS, "reachable")
        except Exception as exc:
            r.add("database", FAIL, f"{type(exc).__name__}: {exc}")
    else:
        r.add("database", FAIL, "no database given")

    # Everything below talks to the exchange, read-only.
    client = BinanceClient(s.neeldesk_env, s.binance_rest_url, s.binance_api_key, s.binance_api_secret,
                           recv_window=s.recv_window, read_only=True, transport=transport)
    try:
        offset = await _guarded(r, "exchange reachable and clock", client.sync_time())
        if offset is not None:
            limit = s.recv_window / 2
            status = PASS if abs(offset) < limit else FAIL
            r.add("exchange reachable and clock", status,
                  f"clock offset {offset} ms, latency {client.last_latency_ms} ms (limit {int(limit)} ms)")
        info = await _guarded(r, "exchange info", client.exchange_info())
        if info:
            symbols = {x["symbol"] for x in info.get("symbols", [])}
            need = {"BTCUSDT", "ETHUSDT"} - symbols
            r.add("exchange info", FAIL if need else PASS,
                  f"{len(symbols)} symbols" + (f"; missing {sorted(need)}" if need else ""))

        has_keys = bool(s.binance_api_key and s.binance_api_secret)
        if not has_keys:
            r.add("API key", FAIL, "BINANCE_API_KEY / BINANCE_API_SECRET are not set: PAPER only")
        else:
            if s.neeldesk_env == "prod":
                perms = await _guarded(r, "API key permissions", client.api_restrictions())
                if perms is not None:
                    problems = []
                    if perms.get("enableWithdrawals"):
                        problems.append("withdrawals are ENABLED: disable them")
                    if not perms.get("enableFutures"):
                        problems.append("futures trading is not enabled")
                    if perms.get("enableInternalTransfer") or perms.get("permitsUniversalTransfer"):
                        problems.append("transfer permissions are enabled")
                    if problems:
                        r.add("API key permissions", FAIL, "; ".join(problems))
                    else:
                        r.add("API key permissions", PASS, "trading only, withdrawals disabled")
                    r.add("API key IP whitelist", PASS if perms.get("ipRestrict") else WARN,
                          "restricted to whitelisted IPs" if perms.get("ipRestrict")
                          else "no IP whitelist: anyone with the key can use it")
            else:
                r.add("API key permissions", WARN,
                      f"cannot be checked on {s.neeldesk_env}: check that withdrawals are off and the IP is whitelisted "
                      "on the production key before using it")
            account = await _guarded(r, "account read", client.account())
            if account:
                wallet = D(account.get("totalWalletBalance", "0"))
                r.add("account read", PASS if wallet > 0 else WARN, f"wallet {wallet} USDT")
                if account.get("multiAssetsMargin"):
                    r.add("margin asset mode", FAIL, "multi-assets margin mode is on: use single-asset mode")
            mode = await _guarded(r, "position mode", client.position_mode())
            if mode is not None:
                r.add("position mode", FAIL if mode.get("dualSidePosition") else PASS,
                      "hedge mode is on: switch to one-way" if mode.get("dualSidePosition") else "one-way")
            fee = await _guarded(r, "commission rate", client.commission_rate("BTCUSDT"), on_fail=WARN)
            if fee:
                r.add("commission rate", PASS, f"taker {fee.get('takerCommissionRate')} maker {fee.get('makerCommissionRate')}")
    finally:
        await client.close()

    # The AI model.
    llm = LLMClient(s, llm_transport)
    ai_info: dict = {}
    if not llm.configured:
        r.add("AI model", FAIL, "OPENAI_API_KEY is not set: no meetings, no AI plans")
    else:
        caps = await _guarded(r, "AI model", llm.detect())
        if caps:
            ai_info = {"model": caps.model, "api": caps.api, "effort": caps.effort, "max_output": caps.max_output,
                       "efforts_accepted": caps.efforts_accepted, "strict_schema": caps.strict_ok}
            r.add("AI model", PASS, f"{caps.model} via {caps.api}, effort {caps.effort or 'default'}, "
                                    f"max output {caps.max_output}, strict schema ok")
    await llm.close()

    # The safety self-test.
    tests = await run_selftest()
    for t in tests:
        r.add("self-test: " + t["name"], PASS if t["ok"] else FAIL, t["detail"])

    report = {"ts": now_ms(), "passed": r.passed, "config_hash": config_hash(s), "env": s.neeldesk_env,
              "checks": r.checks, "ai": ai_info}
    if store is not None:
        await store.put("kv", "preflight", report)
    if desk is not None:
        desk.preflight = report
    if not quiet:
        for c in r.checks:
            print(f"[{c['status']:<4}] {c['name']}: {c['detail']}")
        print("PREFLIGHT " + ("PASSED" if report["passed"] else "FAILED"))
    return report


def main_sync(s: Settings, store) -> int:
    report = asyncio.run(run_preflight(s, store))
    return 0 if report["passed"] else 1
