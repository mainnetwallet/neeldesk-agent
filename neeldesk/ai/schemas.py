"""Strict output schema for every agent role."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..domain import Invalidation, TakeProfit, Trail, Trigger

Direction = Literal["LONG", "SHORT", "NO_TRADE"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Candidate(_Out):
    symbol: str
    reason: str


class ScannerOut(_Out):
    candidates: list[Candidate]


class Report(_Out):
    summary: str
    bias: Direction
    confidence: float
    key_points: list[str]
    cited_fields: list[str]
    would_prove_wrong: str


class NewsReport(_Out):
    summary: str
    block_for_event_risk: bool
    block_reason: str
    cited_headlines: list[str]


class ExposureReport(_Out):
    summary: str
    concerns: list[str]


class HistoryReport(_Out):
    summary: str
    sample_size: int
    observations: list[str]


class Question(_Out):
    to: Literal["technical", "orderflow", "derivatives"]
    question: str


class DebateTurn(_Out):
    argument: str
    rebuttals: list[str]
    questions: list[Question]


class Answers(_Out):
    answers: list[str]


class Vote(_Out):
    vote: Direction
    confidence: float
    changed_from_first_view: bool
    why: str


class PlanDraft(_Out):
    setup: Literal["S0", "S1", "S2", "S3", "S4", "AGENT"]
    direction: Literal["LONG", "SHORT"]
    trigger: Trigger
    entry_zone: list[float]
    stop_loss: float
    take_profits: list[TakeProfit]
    trail: Trail
    margin_pct: float
    leverage: int
    invalidation: list[Invalidation]
    valid_until: str
    time_stop_bars: int
    confidence: float
    size_reason: str
    stated_loss_at_stop_usdt: float
    thesis: str
    evidence: list[str]


class HeadDecision(_Out):
    reasoning: str
    plan: PlanDraft | None


class NumberCheck(_Out):
    item: str
    ok: bool
    note: str


class CriticOut(_Out):
    premortem: str
    checks: list[NumberCheck]
    veto: bool
    reasons: list[str]


class PositionAction(_Out):
    trade_id: str
    action: Literal["HOLD", "TIGHTEN_STOP", "ADD", "REDUCE", "CLOSE", "CHANGE_TARGETS"]
    stop: float | None
    margin_pct: float | None
    close_pct: float | None
    take_profits: list[TakeProfit] | None
    reason: str


class PositionOut(_Out):
    actions: list[PositionAction]


class ReviewOut(_Out):
    what_happened: str
    thesis_held: bool
    observations: list[str]
