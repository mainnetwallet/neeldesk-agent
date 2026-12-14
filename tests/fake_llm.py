"""A scripted OpenAI-compatible endpoint for tests. Its answers are fixtures, not model output."""
from __future__ import annotations

import asyncio
import json

import httpx


class FakeLLM:
    def __init__(self, *, direction="LONG", plan: dict | None = None, efforts=("high", "medium", "low"),
                 max_output=32_000, apis=("responses",)):
        self.direction, self.plan, self.efforts, self.max_output, self.apis = direction, plan, efforts, max_output, apis
        self.calls: list[tuple[str, str, dict]] = []  # (api, schema name, body)
        self.overrides: dict[str, list] = {}
        self.delay = 0.0

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def answers(self, name: str, text: str) -> dict:
        d = self.direction
        report = {"summary": "s", "bias": d, "confidence": 0.6, "key_points": ["k"], "cited_fields": ["ohlcv_15m"],
                  "would_prove_wrong": "w"}
        return {
            "probe": {"ok": True, "echo": "neeldesk"},
            "ScannerOut": {"candidates": []},
            "Report": report,
            "NewsReport": {"summary": "s", "block_for_event_risk": False, "block_reason": "", "cited_headlines": []},
            "ExposureReport": {"summary": "flat", "concerns": []},
            "HistoryReport": {"summary": "few", "sample_size": 1, "observations": []},
            "DebateTurn": {"argument": "a", "rebuttals": [],
                           "questions": [{"to": "technical", "question": "why?"}]},
            "Answers": {"answers": ["because"]},
            "Vote": {"vote": d, "confidence": 0.6, "changed_from_first_view": False, "why": "y"},
            "HeadDecision": {"reasoning": "r", "plan": self.plan},
            "CriticOut": {"premortem": "p", "checks": [], "veto": False, "reasons": []},
            "PositionOut": {"actions": []},
            "ReviewOut": {"what_happened": "h", "thesis_held": True, "observations": ["o"]},
        }[name]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "gpt-6.3-astra"})
        body = json.loads(request.content)
        api = "responses" if request.url.path.endswith("/responses") else "chat"
        if api == "responses":
            name = body["text"]["format"]["name"]
            effort = body.get("reasoning", {}).get("effort")
            limit = body["max_output_tokens"]
            text = json.dumps(body["input"])
        else:
            name = body.get("response_format", {}).get("json_schema", {}).get("name", "probe")
            effort, limit = body.get("reasoning_effort"), body["max_completion_tokens"]
            text = json.dumps(body["messages"])
        self.calls.append((api, name, body))
        if api not in self.apis:
            return httpx.Response(404, json={"error": "no such endpoint"})
        if effort and effort not in self.efforts:
            return httpx.Response(400, json={"error": f"unsupported reasoning effort {effort}"})
        if limit > self.max_output:
            return httpx.Response(400, json={"error": "max_output_tokens is too large"})
        if self.delay:
            await asyncio.sleep(self.delay)
        queued = self.overrides.get(name)
        if queued:
            item = queued.pop(0) if len(queued) > 1 else queued[0]
            if isinstance(item, int):
                return httpx.Response(item, json={"error": "injected"})
            answer = item
        else:
            answer = self.answers(name, text)
        content = answer if isinstance(answer, str) else json.dumps(answer)
        usage = {"input_tokens": 100, "output_tokens": 20}
        if api == "responses":
            return httpx.Response(200, json={"status": "completed", "usage": usage, "output": [
                {"type": "message", "content": [{"type": "output_text", "text": content}]}]})
        return httpx.Response(200, json={"usage": usage, "choices": [
            {"finish_reason": "stop", "message": {"content": content}}]})


def draft(**kw) -> dict:
    from fakes import plan

    p = plan().model_dump()
    out = {k: p[k] for k in ("setup", "direction", "trigger", "entry_zone", "stop_loss", "take_profits", "trail",
                             "margin_pct", "leverage", "invalidation", "valid_until", "time_stop_bars",
                             "confidence", "size_reason", "thesis", "evidence")}
    out["stated_loss_at_stop_usdt"] = 10.0
    out.update(kw)
    return out
