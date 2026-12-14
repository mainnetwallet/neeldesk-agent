import asyncio
from decimal import Decimal

import pytest

from fake_llm import FakeLLM, draft
from fakes import SYM, settings
from neeldesk.ai.desk_agents import Agents, simulate_plan
from neeldesk.ai.llm import LLMClient, LLMError, PrioritySlots, SchemaFailure, strict_schema
from neeldesk.ai.schemas import HeadDecision, Vote
from neeldesk.domain import Candle
from neeldesk.market.news import NewsProvider


def client(fake, **kw):
    s = settings(openai_api_key="sk-test-000000", **kw)
    return LLMClient(s, fake.transport()), s


async def setup(make_rig, fake=None, **kw):
    rig = await make_rig("paper")
    fake = fake or FakeLLM(plan=draft())
    llm, s = client(fake, **kw)
    agents = Agents(llm, rig.store, rig.market, s, NewsProvider(s), rig.desk)
    rig.engine.on_closed = lambda t: agents.on_closed(t)
    return rig, fake, agents


async def hold_meeting(rig, agents):
    assert agents.request_meeting(SYM, 1)
    await agents.meetings[SYM][1]
    return (await rig.store.find("meetings"))[0]


def test_strict_schema_requires_every_field_and_forbids_extras():
    schema = strict_schema(HeadDecision)

    def check(node):
        if isinstance(node, dict):
            if "properties" in node:
                assert node["additionalProperties"] is False and set(node["required"]) == set(node["properties"])
            assert "minItems" not in node and "default" not in node
            for v in node.values():
                check(v)
        elif isinstance(node, list):
            for v in node:
                check(v)

    check(schema)


async def test_detects_highest_supported_effort_and_output_limit():
    llm, _ = client(FakeLLM(efforts=("xhigh", "high"), max_output=64_000))
    caps = await llm.detect()
    assert (caps.api, caps.effort, caps.max_output, caps.strict_ok) == ("responses", "xhigh", 64_000, True)


async def test_falls_back_to_chat_completions():
    llm, _ = client(FakeLLM(apis=("chat",)))
    assert (await llm.detect()).api == "chat"


async def test_detection_fails_loudly():
    llm, _ = client(FakeLLM(apis=()))
    with pytest.raises(LLMError):
        await llm.detect()


async def test_retries_rate_limits_and_repairs_bad_output():
    fake = FakeLLM()
    llm, _ = client(fake)
    good = {"vote": "LONG", "confidence": 1, "changed_from_first_view": False, "why": "y"}
    fake.overrides["Vote"] = [429, 500, "not json", good]
    assert (await llm.call("s", "u", Vote)).vote == "LONG"
    assert llm.usage.calls == 2  # the invalid reply and the repaired one were both counted


async def test_schema_breaker_stops_runaway_loops():
    fake = FakeLLM()
    llm, _ = client(fake, ai_schema_breaker=2)
    fake.overrides["Vote"] = ["junk"]
    for _ in range(2):
        with pytest.raises(SchemaFailure):
            await llm.call("s", "u", Vote)
    sent = len(fake.calls)
    with pytest.raises(LLMError, match="paused"):
        await llm.call("s", "u", Vote)
    assert len(fake.calls) == sent


async def test_priority_slots_serve_nearest_trigger_first():
    slots, order = PrioritySlots(1), []
    await slots.acquire(0)

    async def wait(p):
        await slots.acquire(p)
        order.append(p)
        slots.release()

    tasks = [asyncio.create_task(wait(p)) for p in (9, 1, 5)]
    await asyncio.sleep(0)
    slots.release()
    await asyncio.gather(*tasks)
    assert order == [1, 5, 9]


async def test_meeting_produces_a_plan_that_is_executed_and_reviewed(make_rig):
    rig, fake, agents = await setup(make_rig)
    record = await hold_meeting(rig, agents)
    assert record["status"] == "PLAN", record["outcome"]
    assert [e["agent"] for e in record["transcript"] if e["stage"] == "vote"] == [
        "technical", "orderflow", "derivatives", "head"]
    assert record["usage"]["calls"] > 10
    t = next(iter(rig.engine.trades.values()))
    assert (t.state, t.protection, t.leverage) == ("OPEN", "PROTECTED", 5)
    await rig.price("94")
    await asyncio.gather(*list(agents._tasks))
    closed = await rig.store.get("trades", t.id)
    assert closed["state"] == "REVIEWED"
    assert len(await rig.store.find("vote_scores")) == 4
    assert await rig.store.find("reviews")


async def test_analysts_do_not_see_each_other(make_rig):
    rig, fake, agents = await setup(make_rig)
    await hold_meeting(rig, agents)
    reports = [body for _, name, body in fake.calls if name == "Report"]
    assert len(reports) == 3 and all("transcript" not in str(b["input"]) for b in reports)


@pytest.mark.parametrize("votes", [["LONG", "LONG", "SHORT", "NO_TRADE"], ["LONG", "LONG", "LONG", "NO_TRADE"],
                                   ["SHORT", "LONG", "LONG", "SHORT"]])
async def test_needs_three_of_four_including_the_head(make_rig, votes):
    rig, fake, agents = await setup(make_rig)
    fake.overrides["Vote"] = [{"vote": v, "confidence": 0.5, "changed_from_first_view": False, "why": ""}
                              for v in votes]
    record = await hold_meeting(rig, agents)
    assert record["status"] == "NO_TRADE" and rig.engine.trades == {}


async def test_second_veto_means_no_trade_and_the_plan_is_tracked(make_rig):
    rig, fake, agents = await setup(make_rig)
    fake.overrides["CriticOut"] = [{"premortem": "p", "checks": [], "veto": True, "reasons": ["thin"]}]
    record = await hold_meeting(rig, agents)
    assert record["status"] == "VETO" and rig.engine.trades == {}
    assert sum(name == "CriticOut" for _, name, _ in fake.calls) == 2
    assert [o["kind"] for o in await rig.store.find("outcomes")] == ["REJECTED"]


@pytest.mark.parametrize("schema", ["Report", "Vote", "HeadDecision", "CriticOut"])
async def test_a_missing_agent_means_no_plan(make_rig, schema):
    rig, fake, agents = await setup(make_rig)
    fake.overrides[schema] = ["broken"]
    record = await hold_meeting(rig, agents)
    assert record["status"] == "FAILED" and rig.engine.trades == {}


async def test_slow_model_misses_the_deadline(make_rig):
    rig, fake, agents = await setup(make_rig, meeting_deadline_s=1)
    fake.delay = 2
    record = await hold_meeting(rig, agents)
    assert record["status"] == "DEADLINE" and rig.engine.trades == {}


async def test_configured_but_failing_news_blocks_the_plan(make_rig):
    import httpx

    rig, fake, agents = await setup(make_rig)
    s = settings(news_provider="rss", news_rss_urls="https://example.invalid/rss")
    agents.news = NewsProvider(s, httpx.MockTransport(lambda r: httpx.Response(500)))
    record = await hold_meeting(rig, agents)
    assert record["status"] == "FAILED" and "news" in record["outcome"]


async def test_duplicate_meetings_are_suppressed_and_stale_ones_cancelled(make_rig):
    rig, fake, agents = await setup(make_rig)
    fake.delay = 0.2
    assert agents.request_meeting(SYM, 100)
    assert not agents.request_meeting(SYM, 100)
    first = agents.meetings[SYM][1]
    await asyncio.sleep(0.05)
    assert agents.request_meeting(SYM, 200)
    await asyncio.gather(first, agents.meetings[SYM][1], return_exceptions=True)
    assert first.cancelled()
    assert sorted(m["status"] for m in await rig.store.find("meetings")) == ["CANCELLED", "PLAN"]


async def test_position_manager_actions_go_through_the_engine(make_rig):
    rig, fake, agents = await setup(make_rig)
    await hold_meeting(rig, agents)
    t = next(iter(rig.engine.trades.values()))
    await rig.price("102")
    fake.overrides["PositionOut"] = [{"actions": [{"trade_id": t.id, "action": "TIGHTEN_STOP", "stop": 99.0,
                                                  "margin_pct": None, "close_pct": None, "take_profits": None,
                                                  "reason": "lock"}]}]
    await agents.manage_positions("PAPER")
    assert [s.price for s in await rig.stops()] == [Decimal("99.00")]


def test_outcome_simulation_respects_the_trigger():
    bars = [Candle(i, 100, 101 + i, 99, 100 + i, 1, i) for i in range(1, 15)]
    plan = draft(trigger={"type": "CLOSE_ABOVE", "timeframe": "15m", "price": 103}, stop_loss=95)
    assert simulate_plan(plan, bars, 0) > 0
    plan["trigger"]["price"] = 500
    assert simulate_plan(plan, bars, 0) is None
