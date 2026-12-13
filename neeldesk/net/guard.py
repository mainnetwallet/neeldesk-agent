"""Host allowlist. Every exchange HTTP request and WebSocket connection passes through here.

Rules: https/wss only, exact host match per environment, no credentials or custom ports in the URL,
and outside `prod` no state-changing request may reach a mainnet host.
"""
from __future__ import annotations

from urllib.parse import urlsplit

ALLOWED: dict[str, dict[str, frozenset[str]]] = {
    "prod": {
        "rest": frozenset({"fapi.binance.com", "api.binance.com"}),
        "ws": frozenset({"fstream.binance.com"}),
    },
    "demo": {
        "rest": frozenset({"demo-fapi.binance.com"}),
        "ws": frozenset({"demo-fstream.binance.com", "fstream.binancefuture.com"}),
    },
    "testnet": {
        "rest": frozenset({"testnet.binancefuture.com", "demo-fapi.binance.com"}),
        "ws": frozenset({"fstream.binancefuture.com", "demo-fstream.binance.com"}),
    },
}
# Read-only public history used by the backtest (GET only, never signed).
PUBLIC_DATA_HOSTS = frozenset({"data.binance.vision", "s3-ap-northeast-1.amazonaws.com"})
NON_PROD_HOSTS = frozenset().union(*(v[k] for e, v in ALLOWED.items() if e != "prod" for k in v))


class GuardError(Exception):
    pass


class HostNotAllowed(GuardError):
    pass


class MainnetOrderBlocked(GuardError):
    pass


def is_mainnet(host: str) -> bool:
    host = host.lower().rstrip(".")
    return (host == "binance.com" or host.endswith(".binance.com")) and host not in NON_PROD_HOSTS


def _split(url: str, scheme: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise HostNotAllowed(f"unparseable URL: {exc}") from None
    if parts.scheme != scheme:
        raise HostNotAllowed(f"scheme must be {scheme}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise HostNotAllowed("credentials in URL are not allowed")
    if port not in (None, 443):
        raise HostNotAllowed("custom ports are not allowed")
    if "\\" in url or any(c.isspace() for c in url):
        raise HostNotAllowed("malformed URL")
    return parts.hostname or ""


def check_rest(env: str, method: str, url: str) -> None:
    host = _split(url, "https")
    if env != "prod" and method.upper() != "GET" and is_mainnet(host):
        raise MainnetOrderBlocked(f"{method} to mainnet host {host} refused: NEELDESK_ENV={env}")
    if env not in ALLOWED or host not in ALLOWED[env]["rest"]:
        raise HostNotAllowed(f"host {host!r} is not allowed for REST in env {env!r}")
    if host == "api.binance.com" and method.upper() != "GET":
        raise HostNotAllowed("api.binance.com is read-only here")


def check_ws(env: str, url: str) -> None:
    host = _split(url, "wss")
    if env not in ALLOWED or host not in ALLOWED[env]["ws"]:
        raise HostNotAllowed(f"host {host!r} is not allowed for WebSocket in env {env!r}")


def check_public_data(method: str, url: str) -> None:
    host = _split(url, "https")
    if method.upper() != "GET" or host not in PUBLIC_DATA_HOSTS:
        raise HostNotAllowed(f"public data access refused: {method} {host}")


def check_env_urls(env: str, rest_url: str, ws_url: str) -> None:
    """Fail fast at startup if configured URL overrides do not pass the same checks."""
    check_rest(env, "GET", rest_url)
    check_ws(env, ws_url)
