"""OpenAI-compatible client: capability detection, strict schemas, fallbacks, priority concurrency.

No budget logic: nothing here lowers the model, effort or quality. Retry limits and circuit
breakers only protect against runaway loops and outages.
"""
from __future__ import annotations

import asyncio
import base64
import heapq
import itertools
import json
import logging
import random
import time
from dataclasses import dataclass, field
from decimal import Decimal

import httpx
from pydantic import BaseModel, ValidationError

from ..config import Settings

log = logging.getLogger(__name__)
EFFORTS = ("max", "xhigh", "high", "medium", "low")
OUTPUT_LIMITS = (128_000, 64_000, 32_000, 16_000, 8_000)
UNSUPPORTED_KEYS = ("title", "default", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
                    "minLength", "maxLength", "minItems", "maxItems", "pattern", "format")


class LLMError(Exception):
    pass


class BadRequest(LLMError):
    pass


class SchemaFailure(LLMError):
    pass


class CircuitOpen(LLMError):
    pass


def strict_schema(model: type[BaseModel]) -> dict:
    """Pydantic schema in the shape strict structured outputs accept."""
    def clean(node):
        if isinstance(node, list):
            return [clean(n) for n in node]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key in ("properties", "$defs"):
                out[key] = {name: clean(v) for name, v in value.items()}
            elif key not in UNSUPPORTED_KEYS:
                out[key] = clean(value)
        if out.get("type") == "object" or "properties" in out:
            out["additionalProperties"] = False
            out["required"] = list(out.get("properties", {}))
        return out

    return clean(model.model_json_schema())


class PrioritySlots:
    """A semaphore that serves the lowest priority number first."""

    def __init__(self, limit: int):
        self.limit, self.used = limit, 0
        self._queue: list = []
        self._order = itertools.count()

    async def acquire(self, priority: float) -> None:
        if self.used < self.limit and not self._queue:
            self.used += 1
            return
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._queue, (priority, next(self._order), future))
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self.release()
            raise

    def release(self) -> None:
        self.used -= 1
        while self._queue and self.used < self.limit:
            _, _, future = heapq.heappop(self._queue)
            if not future.done():
                self.used += 1
                future.set_result(None)


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = Decimal(0)

    def add(self, other: "Usage") -> None:
        self.calls += other.calls
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cost += other.cost

    def to_dict(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cost_usd": str(self.cost)}


@dataclass
class Capabilities:
    model: str
    api: str = "responses"  # responses | chat | json
    effort: str | None = "high"
    max_output: int = 32_000
    efforts_accepted: list[str] = field(default_factory=list)
    strict_ok: bool = False


class _Probe(BaseModel):
    ok: bool
    echo: str


class LLMClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.s = settings
        self.http = httpx.AsyncClient(timeout=settings.ai_timeout_s, transport=transport)
        self.caps = Capabilities(settings.openai_model)
        self.slots = PrioritySlots(settings.ai_concurrency)
        self.usage = Usage()
        self._schema_failures = 0
        self._outage = 0
        self._open_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.s.openai_api_key)

    async def close(self) -> None:
        await self.http.aclose()

    # ---- transport ------------------------------------------------------------------------------
    async def _post(self, path: str, body: dict) -> dict:
        if time.monotonic() < self._open_until:
            raise CircuitOpen("AI API circuit breaker is open")
        url = self.s.openai_base_url.rstrip("/") + path
        headers = {"Authorization": f"Bearer {self.s.openai_api_key}"}
        for attempt in range(1, self.s.ai_retry_limit + 1):
            try:
                resp = await self.http.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                error = f"{type(exc).__name__}"
                resp = None
            if resp is not None:
                self._size_from_headers(resp.headers)
                if resp.status_code < 300:
                    self._outage = 0
                    return resp.json()
                error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code < 500 and resp.status_code != 429:
                    raise BadRequest(error)
            if attempt < self.s.ai_retry_limit:
                wait = float(resp.headers.get("retry-after", 0)) if resp is not None else 0
                await asyncio.sleep(wait or min(30, self.s.retry_delay_s * 4 * 2 ** (attempt - 1))
                                    + random.random() * self.s.retry_delay_s)
        self._outage += 1
        if self._outage >= 3:
            self._open_until, self._outage = time.monotonic() + 120, 0
            log.error("AI API outage: pausing calls for 120s")
        raise LLMError(f"AI API unavailable after {self.s.ai_retry_limit} attempts: {error}")

    def _size_from_headers(self, headers) -> None:
        remaining = headers.get("x-ratelimit-remaining-requests")
        if remaining and remaining.isdigit():
            self.slots.limit = max(1, min(self.s.ai_concurrency, int(remaining) // 2 or 1))

    def _count(self, data: dict) -> Usage:
        u = data.get("usage") or {}
        tokens_in = u.get("input_tokens", u.get("prompt_tokens", 0))
        tokens_out = u.get("output_tokens", u.get("completion_tokens", 0))
        cost = (self.s.ai_price_in_per_mtok * tokens_in + self.s.ai_price_out_per_mtok * tokens_out) / 1_000_000
        usage = Usage(1, tokens_in, tokens_out, cost)
        self.usage.add(usage)
        return usage

    # ---- request shapes -------------------------------------------------------------------------
    def _request(self, api: str, system: str, user: str, images: list[bytes], schema: dict, name: str,
                 effort: str | None, max_output: int) -> tuple[str, dict]:
        urls = ["data:image/png;base64," + base64.b64encode(i).decode() for i in images]
        if api == "responses":
            content = [{"type": "input_text", "text": user}]
            content += [{"type": "input_image", "image_url": u} for u in urls]
            body = {"model": self.caps.model, "instructions": system,
                    "input": [{"role": "user", "content": content}], "max_output_tokens": max_output,
                    "text": {"format": {"type": "json_schema", "name": name, "strict": True, "schema": schema}}}
            if effort:
                body["reasoning"] = {"effort": effort}
            return "/responses", body
        content = [{"type": "text", "text": user}] + [{"type": "image_url", "image_url": {"url": u}} for u in urls]
        if api == "json":
            system += "\nReturn only one JSON object matching this JSON schema:\n" + json.dumps(schema)
        body = {"model": self.caps.model, "max_completion_tokens": max_output,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
        if api == "chat":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": name, "strict": True, "schema": schema}}
        else:
            body["response_format"] = {"type": "json_object"}
        if effort:
            body["reasoning_effort"] = effort
        return "/chat/completions", body

    @staticmethod
    def _text(api: str, data: dict) -> str:
        if api == "responses":
            if data.get("status") == "incomplete":
                raise SchemaFailure(f"incomplete response: {data.get('incomplete_details')}")
            parts = [c.get("text", "") for item in data.get("output", []) if item.get("type") == "message"
                     for c in item.get("content", []) if c.get("type") == "output_text"]
            if not parts:
                raise SchemaFailure("response has no output text (refusal or empty)")
            return "".join(parts)
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise SchemaFailure("response was cut off at the output limit")
        content = choice["message"].get("content")
        if not content:
            raise SchemaFailure("response has no content (refusal or empty)")
        return content

    # ---- capability detection -------------------------------------------------------------------
    async def model_exists(self, model: str) -> bool | None:
        """None when the provider has no model listing or retrieval endpoint."""
        try:
            resp = await self.http.get(self.s.openai_base_url.rstrip("/") + f"/models/{model}",
                                       headers={"Authorization": f"Bearer {self.s.openai_api_key}"})
        except httpx.HTTPError:
            return None
        if resp.status_code < 300:
            return True
        if resp.status_code == 404 and "model" in resp.text.lower():
            return False
        return None

    async def _probe(self, api: str, effort: str | None, max_output: int) -> bool:
        path, body = self._request(api, "Reply in the required schema.", 'Set ok=true and echo="neeldesk".',
                                   [], strict_schema(_Probe), "probe", effort, max_output)
        data = await self._post(path, body)
        self._count(data)
        return _Probe.model_validate_json(self._text(api, data)).ok

    async def detect(self) -> Capabilities:
        """Find the best supported effort and output limit, from the highest downward."""
        if not self.configured:
            raise LLMError("OPENAI_API_KEY is not set")
        candidates = [m for m in (self.s.openai_model, self.s.openai_fallback_model) if m]
        errors = []
        for model in candidates:
            if await self.model_exists(model) is False:
                errors.append(f"{model}: not found by the provider")
                continue
            self.caps = Capabilities(model)
            for api in ("responses", "chat"):
                for effort in (*EFFORTS, None):
                    result = await self._try_limits(api, effort, errors)
                    if result:
                        self.caps.api, self.caps.effort, self.caps.max_output = api, effort, result
                        self.caps.strict_ok = True
                        self.caps.efforts_accepted = [e for e in EFFORTS[EFFORTS.index(effort):]] if effort else []
                        return self.caps
        raise LLMError("no strict-schema call succeeded on Responses or Chat Completions: " + "; ".join(errors[-4:]))

    async def _try_limits(self, api: str, effort: str | None, errors: list) -> int | None:
        for limit in OUTPUT_LIMITS:
            try:
                if await self._probe(api, effort, limit):
                    return limit
                return None
            except BadRequest as exc:
                text = str(exc).lower()
                errors.append(f"{api}/{effort}/{limit}: {str(exc)[:160]}")
                if "token" in text and "effort" not in text:
                    continue  # try a smaller output limit
                return None
            except (SchemaFailure, ValidationError, KeyError) as exc:
                errors.append(f"{api}/{effort}: {exc}")
                return None
        return None

    # ---- calls ----------------------------------------------------------------------------------
    async def call(self, system: str, user: str, model: type[BaseModel], *, images: list[bytes] | None = None,
                   priority: float = 10, usage: Usage | None = None) -> BaseModel:
        if not self.configured:
            raise LLMError("OPENAI_API_KEY is not set")
        if self._schema_failures >= self.s.ai_schema_breaker:
            if time.monotonic() < self._open_until:
                raise CircuitOpen("repeated schema failures: paused")
            self._schema_failures = 0
        schema, name = strict_schema(model), model.__name__
        order = ["responses", "chat", "json"]
        apis = order[order.index(self.caps.api):]
        await self.slots.acquire(priority)
        try:
            last: Exception | None = None
            for api in apis:
                prompt = user
                for attempt in range(2):
                    path, body = self._request(api, system, prompt, images or [], schema, name,
                                               self.caps.effort, self.caps.max_output)
                    try:
                        data = await self._post(path, body)
                        spent = self._count(data)
                        if usage is not None:
                            usage.add(spent)
                        text = self._text(api, data)
                        result = model.model_validate_json(text)
                        self._schema_failures = 0
                        return result
                    except BadRequest as exc:
                        last = exc
                        break  # this API shape is not accepted: fall back
                    except (ValidationError, SchemaFailure, KeyError, ValueError) as exc:
                        last = exc
                        prompt = f"{user}\n\nYour previous reply was invalid: {str(exc)[:800]}\nReply again, corrected."
            self._schema_failures += 1
            if self._schema_failures >= self.s.ai_schema_breaker:
                self._open_until = time.monotonic() + 300
                log.error("AI schema circuit breaker opened")
            raise SchemaFailure(f"{name}: {str(last)[:400]}")
        finally:
            self.slots.release()
