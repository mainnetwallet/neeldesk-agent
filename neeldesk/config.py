"""All settings. Every limit and default is a configuration value; overrides are logged."""
from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from decimal import Decimal
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, field_validator

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_URLS = {
    "prod": ("https://fapi.binance.com", "wss://fstream.binance.com"),
    "demo": ("https://demo-fapi.binance.com", "wss://demo-fstream.binance.com"),
    "testnet": ("https://testnet.binancefuture.com", "wss://fstream.binancefuture.com"),
}

SECRET_FIELDS = {
    "binance_api_key", "binance_api_secret", "openai_api_key", "dashboard_password_hash",
    "session_secret", "telegram_bot_token", "news_api_key", "backup_passphrase", "database_url",
}

# Settings whose change invalidates a preflight result (spec 16).
HASHED_FIELDS = (
    "neeldesk_env", "binance_rest_url", "binance_ws_url", "openai_base_url", "openai_model",
    "openai_fallback_model", "exec_max_spread_bps", "data_max_age_s", "margin_buffer_pct",
    "stop_working_type", "stop_place_retries", "pm_reject_averaging_down", "scanner_top_n",
    "min_quote_volume", "max_spread_bps", "min_listing_age_days", "s0_lookbacks",
    "shock_atr_mult", "funding_extreme", "meeting_deadline_s", "recv_window",
)


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    neeldesk_env: Literal["prod", "demo", "testnet"] = "demo"
    binance_rest_url: str = ""
    binance_ws_url: str = ""
    binance_api_key: str = ""
    binance_api_secret: str = ""
    allow_live: bool = False
    recv_window: int = 5000

    database_url: str = ""
    test_database_url: str = ""

    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8420
    dashboard_user: str = "admin"
    dashboard_password_hash: str = ""
    session_secret: str = ""
    cookie_secure: bool = False
    session_hours: int = 12

    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-6.3-astra"
    openai_fallback_model: str = ""
    ai_concurrency: int = 8
    ai_retry_limit: int = 4
    ai_schema_breaker: int = 5
    ai_timeout_s: float = 600
    ai_price_in_per_mtok: Decimal = Decimal("0")
    ai_price_out_per_mtok: Decimal = Decimal("0")
    ai_cost_alert_usd: Decimal = Decimal("0")
    meeting_deadline_s: int = 600

    paper_start_balance: Decimal = Decimal("20")
    benchmark_balance: Decimal = Decimal("10000")
    paper_latency_ms: int = 150
    paper_pessimistic_slippage_bps: Decimal = Decimal("5")
    paper_queue_mult: Decimal = Decimal("1")
    default_taker_fee: Decimal = Decimal("0.0005")
    default_maker_fee: Decimal = Decimal("0.0002")

    min_quote_volume: Decimal = Decimal("50000000")
    max_spread_bps: Decimal = Decimal("8")
    min_listing_age_days: int = 30
    scanner_top_n: int = 12
    exec_max_spread_bps: Decimal = Decimal("15")
    data_max_age_s: float = 10
    margin_buffer_pct: Decimal = Decimal("1")
    stop_working_type: Literal["MARK_PRICE", "CONTRACT_PRICE"] = "MARK_PRICE"
    stop_place_retries: int = 3
    retry_delay_s: float = 0.5
    pm_reject_averaging_down: bool = True
    s0_lookbacks: str = "5,10,20,30,60,90,150,250,360"
    shock_atr_mult: float = 2.5
    funding_extreme: float = 0.0005

    news_provider: Literal["none", "rss", "api"] = "none"
    news_rss_urls: str = ""
    news_api_url: str = ""
    news_api_key: str = ""

    telegram_bot_token: str = ""
    telegram_allowed_chat_ids: str = ""

    display_tz: str = "Asia/Dhaka"
    backup_passphrase: str = ""
    backup_keep: int = 14
    log_level: str = "INFO"
    run_dir: Path = ROOT / "run"
    log_dir: Path = ROOT / "logs"

    @field_validator("binance_rest_url", "binance_ws_url")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip().rstrip("/")

    def model_post_init(self, _ctx) -> None:
        rest, ws = DEFAULT_URLS[self.neeldesk_env]
        self.binance_rest_url = self.binance_rest_url or rest
        self.binance_ws_url = self.binance_ws_url or ws

    @property
    def lookbacks(self) -> list[int]:
        return [int(x) for x in self.s0_lookbacks.split(",") if x.strip()]

    @property
    def chat_ids(self) -> set[int]:
        return {int(x) for x in self.telegram_allowed_chat_ids.split(",") if x.strip()}

    def secrets(self) -> list[str]:
        return [str(getattr(self, f)) for f in SECRET_FIELDS if len(str(getattr(self, f))) >= 6]

    def overrides(self) -> dict[str, str]:
        """Non-default, non-secret values, for the startup log."""
        out = {}
        for name, field in type(self).model_fields.items():
            if name in SECRET_FIELDS or name in ("run_dir", "log_dir"):
                continue
            value = getattr(self, name)
            if value != field.default and not (name.startswith("binance_") and value in DEFAULT_URLS[self.neeldesk_env]):
                out[name] = str(value)
        return out


def load_settings(env_file: Path | None = None, **extra) -> Settings:
    path = env_file or Path(os.environ.get("NEELDESK_ENV_FILE", ROOT / ".env"))
    raw: dict[str, str] = {}
    if path.exists():
        raw.update({k: v for k, v in dotenv_values(path, encoding="utf-8").items() if v is not None})
    raw.update(os.environ)
    fields = Settings.model_fields
    data = {k.lower(): v for k, v in raw.items() if k.lower() in fields and v != ""}
    data.update(extra)
    return Settings(**data)


@lru_cache(maxsize=1)
def code_version() -> str:
    h = hashlib.sha256()
    pkg = Path(__file__).resolve().parent
    for p in sorted(pkg.rglob("*")):
        if p.suffix in (".py", ".md") and "__pycache__" not in p.parts:
            h.update(p.relative_to(pkg).as_posix().encode())
            h.update(p.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def config_hash(s: Settings) -> str:
    payload = {k: str(getattr(s, k)) for k in HASHED_FIELDS}
    payload["key_fingerprint"] = hashlib.sha256(("neeldesk:" + s.binance_api_key).encode()).hexdigest()[:16]
    payload["code_version"] = code_version()
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
