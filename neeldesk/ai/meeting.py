"""The trade meeting. Code runs the shared transcript; every failure means no new plan."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from pydantic import ValidationError

from ..domain import TradePlan
from ..market import regime as rg
from ..market.news import NewsProvider, NewsUnavailable
from ..util import D, iso, new_id, now_ms
from ..trading.validate import Rejection, check_plan_shape, entry_limit, size_order
from . import context, schemas
from .llm import LLMClient, Usage

log = logging.getLogger(__name__)
PROMPTS = Path(__file__).parent / "prompts"
ANALYSTS = ("technical", "orderflow", "derivatives")
ROLE_BLOCKS = {
    "technical": ("ohlcv_", "indicators_", "regime", "majors"),
    "orderflow": ("order_book", "aggressive_flow", "liquidations", "ohlcv_1m", "ohlcv_5m"),
    "derivatives": ("derivatives", "majors", "indicators_1h", "regime"),
}


def prompt(role: str) -> tuple[str, str]:
    """(system prompt, version tag) for one role."""
    common = (PROMPTS / "common.md").read_text(encoding="utf-8").split("\n", 1)
    own = (PROMPTS / f"{role}.md").read_text(encoding="utf-8").split("\n", 1)
    version = f"{role}@{own[0].split(':')[1].strip()}/common@{common[0].split(':')[1].strip()}"
    return f"{common[1].strip()}\n\n{own[1].strip()}", version


class MeetingFailed(Exception):
    pass


class Meeting:
    def __init__(self, llm: LLMClient, store, market, settings, news: NewsProvider, engines: dict,
                 *, symbol: str, setup: str, signal: dict | None = None, priority: float = 10,
                 playbook: str = "", challenger: str = ""):
        self.llm, self.store, self.market, self.s, self.news, self.engines = llm, store, market, settings, news, engines
        self.symbol, self.setup, self.signal, self.priority = symbol, setup, signal, priority
        self.playbook, self.challenger = playbook, challenger
        self.usage = Usage()
        self.record = {"decision_id": new_id("d"), "ts": now_ms(), "symbol": symbol, "setup": setup,
                       "books": sorted(engines), "status": "RUNNING", "outcome": "", "transcript": [],
                       "votes": {}, "pre_votes": {}, "plan": None, "signal": signal, "prompt_versions": [],
                       "usage": {}}

    # ---- plumbing --------------------------------------------------------------------------------
    async def save(self) -> None:
        self.record["usage"] = self.usage.to_dict()
        await self.store.put("meetings", self.record["decision_id"], self.record, ts=self.record["ts"])

    async def say(self, agent: str, stage: str, content) -> None:
        if hasattr(content, "model_dump"):
            content = content.model_dump(mode="json")
        self.record["transcript"].append({"ts": now_ms(), "agent": agent, "stage": stage, "content": content})
        await self.save()

    def transcript(self) -> str:
        return json.dumps([{k: e[k] for k in ("agent", "stage", "content")} for e in self.record["transcript"]],
                          separators=(",", ":"), default=str)

    async def ask(self, role: str, task: str, payload, model, *, images=None, system_role: str | None = None,
                  extra: str = ""):
        system, version = prompt(system_role or role)
        if self.playbook and role in ("head", "critic", "vote"):
            system += f"\n\nDesk playbook (active version):\n{self.playbook}"
        if version not in self.record["prompt_versions"]:
            self.record["prompt_versions"].append(version)
        body = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"), default=str)
        return await self.llm.call(system + extra, f"{task}\n\n{body}", model, images=images,
                                   priority=self.priority, usage=self.usage)

    # ---- the meeting -----------------------------------------------------------------------------
    async def run(self) -> tuple[TradePlan | None, dict]:
        try:
            async with asyncio.timeout(self.s.meeting_deadline_s):
                plan = await self._run()
        except TimeoutError:
            return await self._end("DEADLINE", "meeting missed its deadline: no plan"), self.record
        except asyncio.CancelledError:
            await self._end("CANCELLED", "cancelled: the setup went stale")
            raise
        except NewsUnavailable as exc:
            return await self._end("FAILED", f"configured news provider failing: {exc}"), self.record
        except Exception as exc:
            log.warning("meeting %s failed: %s", self.record["decision_id"], exc)
            return await self._end("FAILED", f"{type(exc).__name__}: {str(exc)[:300]}"), self.record
        return plan, self.record

    async def _end(self, status: str, outcome: str, plan: TradePlan | None = None) -> TradePlan | None:
        self.record.update(status=status, outcome=outcome, ended_ms=now_ms(),
                           plan=plan.model_dump() if plan else None)
        await self.save()
        return plan

    async def _run(self) -> TradePlan | None:
        await self.save()
        m, sym = self.market, self.symbol
        regime = rg.classify(m.closed(sym, "1h")[-200:], self.s.shock_atr_mult)
        blocks = context.market_blocks(m, sym, self.s)
        accounts = {b: await context.account_block(e, sym, m, self.s) for b, e in self.engines.items()}
        stats = await context.setup_statistics(self.store, sym, regime)
        head_blocks = {k: v for k, v in blocks.items() if not k.startswith("ohlcv_1m") and k != "ohlcv_5m"}
        base = {"symbol": sym, "now": iso(now_ms()), "setup_signal": self.signal or "none (scanner candidate)",
                "regime": regime}
        images = context.charts(m, sym)

        # 1. independent reports and pre-votes: analysts do not see each other
        news_items = await self.news.latest()

        async def analyst(role):
            keys = ROLE_BLOCKS[role]
            data = {**base, "data": {k: v for k, v in blocks.items() if k.startswith(keys)}}
            return await self.ask(role, "Give your independent report and first view.", data, schemas.Report,
                                  images=images if role == "technical" else None)

        async def news_report():
            if news_items is None:
                return {"summary": "no data: no news provider configured", "block_for_event_risk": False,
                        "block_reason": "", "cited_headlines": []}
            return await self.ask("news", "Report on these headlines.", {**base, "headlines": news_items},
                                  schemas.NewsReport)

        async def exposure():
            return await self.ask("exposure", "Report current exposure.", {**base, "books": accounts},
                                  schemas.ExposureReport)

        async def history():
            past = await self.store.find("reviews", {"symbol": sym}, limit=20)
            total = sum(v["trades"] for book in ("ai_book", "code_only") for v in stats[book].values())
            if not past and not total:
                return {"summary": "no history", "sample_size": 0, "observations": []}
            return await self.ask("history", "Report similar past trades.",
                                  {**base, "statistics": stats, "reviews": past}, schemas.HistoryReport)

        results = await _gather(analyst("technical"), analyst("orderflow"), analyst("derivatives"),
                                news_report(), exposure(), history())
        for agent, report in zip((*ANALYSTS, "news", "exposure", "history"), results):
            await self.say(agent, "report", report)
        self.record["pre_votes"] = {role: r.bias for role, r in zip(ANALYSTS, results)}
        news = results[3]
        if not isinstance(news, dict) and news.block_for_event_risk:
            return await self._end("NO_TRADE", f"news block: {news.block_reason}")

        # 2. discussion: at most two rounds
        for round_no in (1, 2):
            turns = await _gather(*(self.ask(side, f"Discussion round {round_no}.",
                                             {**base, "transcript": self.transcript()}, schemas.DebateTurn)
                                    for side in ("bull", "bear")))
            questions: dict[str, list[str]] = {}
            for side, turn in zip(("bull", "bear"), turns):
                await self.say(side, f"round{round_no}", turn)
                for q in turn.questions:
                    questions.setdefault(q.to, []).append(f"{side}: {q.question}")
            if not questions:
                break
            roles = list(questions)
            answers = await _gather(*(self.ask(
                role, "Answer these questions.",
                {**base, "questions": questions[role], "transcript": self.transcript(),
                 "data": {k: v for k, v in blocks.items() if k.startswith(ROLE_BLOCKS[role])}},
                schemas.Answers, system_role="answer") for role in roles))
            for role, answer in zip(roles, answers):
                await self.say(role, f"answer{round_no}", answer)

        # 3. final vote
        voters = (*ANALYSTS, "head")
        votes = await _gather(*(self.ask(
            "vote", f"You are the {role} voter. Give your final vote.",
            {**base, "your_first_view": self.record["pre_votes"].get(role), "transcript": self.transcript(),
             **({"data": head_blocks, "books": accounts} if role == "head" else {})}, schemas.Vote)
            for role in voters))
        for role, vote in zip(voters, votes):
            self.record["votes"][role] = vote.model_dump()
            await self.say(role, "vote", vote)

        # 4. decision: at least 3 of 4 in one direction, including the Head Trader
        head = votes[3].vote
        if head == "NO_TRADE" or sum(v.vote == head for v in votes) < 3:
            majority = next((d for d in ("LONG", "SHORT") if sum(v.vote == d for v in votes) >= 2), None)
            self.record["rejected_direction"] = majority
            return await self._end("NO_TRADE", "no 3 of 4 majority including the Head Trader")

        head_payload = {**base, "agreed_direction": head, "data": head_blocks, "books": accounts,
                        "statistics": stats}
        plan, problem = await self._head_plan(head_payload, head, regime, self.playbook)
        if plan is None:
            self.record["rejected_direction"] = head
            return await self._end("NO_TRADE", problem)
        if self.challenger:
            await self._shadow_challenger(head_payload, head, regime)

        # 5. pre-mortem, one revision, second veto is final
        for attempt in (1, 2):
            checks = self._code_checks(plan, accounts)
            await self.say("code", "checks", checks)
            critic = await self.ask("critic", "Run the pre-mortem and check the plan.",
                                    {**base, "plan": plan.model_dump(), "code_checks": checks, "data": head_blocks,
                                     "books": accounts, "transcript": self.transcript()}, schemas.CriticOut)
            await self.say("critic", f"premortem{attempt}", critic)
            if not critic.veto:
                return await self._end("PLAN", "plan approved", plan)
            if attempt == 2:
                break
            revised, problem = await self._head_plan(
                {**head_payload, "your_vetoed_plan": plan.model_dump(), "critic": critic.model_dump(),
                 "code_checks": checks}, head, regime, self.playbook, stage="revision")
            if revised is None:
                break
            plan = revised
        self.record["vetoed_plan"] = plan.model_dump()
        return await self._end("VETO", "Critic vetoed: " + "; ".join(critic.reasons)[:300])

    async def _head_plan(self, payload, direction, regime, playbook, stage="plan") -> tuple[TradePlan | None, str]:
        decision = await self.ask("head", "Write the Trade Plan.", {**payload, "transcript": self.transcript()},
                                  schemas.HeadDecision)
        await self.say("head", stage, decision)
        draft = decision.plan
        if draft is None:
            return None, "Head Trader stood aside"
        if draft.direction != direction:
            return None, "plan direction does not match the vote"
        data = draft.model_dump(exclude={"stated_loss_at_stop_usdt"})
        if draft.setup != "AGENT" and (not self.signal or self.signal.get("setup") != draft.setup
                                       or self.signal.get("direction") != draft.direction):
            data["setup"] = "AGENT"  # a setup name is only for trades that follow that signal
        try:
            plan = TradePlan(plan_id=new_id("p"), decision_id=self.record["decision_id"], symbol=self.symbol,
                             regime=regime, **data)
            check_plan_shape(plan)
        except (ValidationError, Rejection) as exc:
            await self.say("code", "rejected", str(exc)[:400])
            return None, f"plan cannot work: {str(exc)[:200]}"
        return plan, ""

    def _code_checks(self, plan: TradePlan, accounts: dict) -> dict:
        """Numbers computed by code for the Critic and the record. Nothing is changed here."""
        out = {}
        info = self.market.symbols[self.symbol]
        for book, account in accounts.items():
            data = account.get("data")
            if not data:
                out[book] = {"problem": "account data unavailable"}
                continue
            try:
                from ..trading.base import SymbolRules, Bracket

                rules = SymbolRules([Bracket(D("1e12"), data["max_leverage_first_bracket"], D("0.01"))],
                                    D(data["fees"]["taker"]))
                sizing = size_order(plan, info, rules, equity=D(data["equity_usdt"]),
                                    available=D(data["available_margin_usdt"]), entry_ref=entry_limit(plan, info))
                out[book] = {"qty": str(sizing.qty), "notional": str(round(sizing.notional, 4)),
                             "margin": str(round(sizing.margin, 4)), "approx_liquidation": str(round(sizing.liq_price, 6)),
                             "loss_at_stop_usdt": str(round(sizing.loss_at_stop, 4)),
                             "single_exit": len(sizing.targets) < len(plan.take_profits)}
            except Rejection as exc:
                out[book] = {"would_be_rejected": str(exc)}
        return out

    async def _shadow_challenger(self, payload, direction, regime) -> None:
        """Run the challenger playbook on the same transcript; its plan is only evaluated, never sent."""
        champion, self.playbook = self.playbook, self.challenger
        try:
            decision = await self.ask("head", "Write the Trade Plan.", {**payload, "transcript": self.transcript()},
                                      schemas.HeadDecision)
            self.record["challenger_plan"] = decision.plan.model_dump(mode="json") if decision.plan else None
        except Exception as exc:
            log.warning("challenger failed: %s", exc)
        finally:
            self.playbook = champion


async def _gather(*coroutines):
    """Parallel calls; the first failure cancels the rest."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(c) for c in coroutines]
    except* Exception as errors:
        raise MeetingFailed(str(errors.exceptions[0])[:300]) from None
    return [t.result() for t in tasks]
