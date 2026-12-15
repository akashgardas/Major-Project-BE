"""Content-free events collected at the boundary of educational generation."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from typing import Literal
from uuid import uuid4

from app.orchestration.evaluator import EvaluationResult
from app.orchestration.tasks import ProviderName, TaskType
from app.rosetta.handler import (
    InvalidGenerationResponse, ProviderError, ProviderTimeout, SafetyRefusal, UnsupportedGenerationRequest,
)
from app.rosetta.schemas import TokenUsage

request_correlation_id: ContextVar[str | None] = ContextVar("request_correlation_id", default=None)
Outcome = Literal["succeeded", "failed", "refused", "insufficient_context"]


def correlation_id() -> str:
    return request_correlation_id.get() or str(uuid4())


def error_category(error: Exception) -> str:
    if isinstance(error, SafetyRefusal):
        return "safety_refusal"
    if isinstance(error, ProviderTimeout):
        return "provider_timeout"
    if isinstance(error, UnsupportedGenerationRequest):
        return "unsupported_request"
    if isinstance(error, InvalidGenerationResponse):
        return "invalid_response"
    if isinstance(error, ProviderError):
        status = error.status_code
        if status in (401, 403):
            return "provider_auth"
        if status == 429:
            return "rate_limited"
        if status == 404 or status is not None and status >= 500:
            return "provider_unavailable"
        return "provider_error"
    return "execution_error"


@dataclass(frozen=True)
class EvaluationObservation:
    passed: bool | None = None
    method: str | None = None
    quality_score: float | None = None

    @classmethod
    def from_evaluation(cls, result: EvaluationResult) -> "EvaluationObservation":
        if result.judge_status == "completed" and result.quality_score is not None:
            return cls(result.accepted, "local_validation_and_llm_rubric", result.quality_score)
        return cls(result.accepted, "local_validation")


@dataclass(frozen=True)
class ExecutionEvent:
    request_id: str
    execution_id: str
    task: TaskType
    kind: Literal["request", "attempt"]
    timestamp: datetime
    provider: ProviderName | None
    model: str | None
    outcome: Outcome
    attempt_number: int | None = None
    latency_ms: float | None = None
    latency_censored: bool = False
    usage: TokenUsage | None = None
    evaluation: EvaluationObservation = EvaluationObservation()
    retried: bool = False
    fallback: bool = False
    error_category: str | None = None
    parent_execution_id: str | None = None


@dataclass
class AttemptObservation:
    provider: ProviderName
    model: str
    started_at: float | None = None
    finished_at: float | None = None
    timed_out_at: float | None = None
    usage: TokenUsage | None = None
    evaluation: EvaluationObservation = EvaluationObservation()
    outcome: Outcome = "failed"
    error: str | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def latency_ms(self) -> float | None:
        end = self.timed_out_at if self.timed_out_at is not None else self.finished_at
        if self.started_at is not None and end is not None:
            return max(0.0, (end - self.started_at) * 1000)
        return None

    def evaluated(self, result: EvaluationResult) -> None:
        self.evaluation = EvaluationObservation.from_evaluation(result)
        safety_blocked = "judge_safety_refusal" in result.failures or result.disposition == "refusal"
        if safety_blocked:
            self.outcome, self.error = "refused", "safety_refusal"
        elif result.accepted:
            self.outcome = "insufficient_context" if result.disposition == "insufficient_context" else "succeeded"
            self.error = None
        elif self.error is None:
            self.error = "judge_rejection" if result.judge_status == "completed" else "validation_failed"


@dataclass
class ExecutionTrace:
    task: TaskType
    request_id: str
    parent_execution_id: str | None = None
    execution_id: str = field(default_factory=lambda: str(uuid4()))
    started_at: float = field(default_factory=monotonic)
    selected: tuple[ProviderName, str] | None = None
    attempts: list[AttemptObservation] = field(default_factory=list)
    children: list["ExecutionTrace"] = field(default_factory=list)
    outcome: Outcome = "failed"
    error: str | None = None
    finished_at: float | None = None
    timestamp: datetime | None = None

    def attempt(self, provider: ProviderName, model: str) -> AttemptObservation:
        attempt = AttemptObservation(provider, model)
        self.attempts.append(attempt)
        return attempt

    def finish(self) -> None:
        self.finished_at = monotonic()
        self.timestamp = datetime.now(timezone.utc)

    def fail_unexpectedly(self) -> None:
        self.error = "execution_error"
        if self.attempts and self.attempts[-1].error is None:
            self.attempts[-1].error = self.error

    def events(self) -> tuple[ExecutionEvent, ...]:
        common = (self.request_id, self.execution_id, self.task)
        provider, model = self.selected or (None, None)
        last = self.attempts[-1] if self.attempts else None
        final_error = self.error or (last.error if last else None)
        events = [
            ExecutionEvent(
                *common, "attempt", attempt.timestamp, attempt.provider, attempt.model, attempt.outcome,
                attempt_number=number, latency_ms=attempt.latency_ms, latency_censored=attempt.timed_out_at is not None,
                usage=attempt.usage, evaluation=attempt.evaluation, retried=number > 1,
                fallback=self.selected != (attempt.provider, attempt.model), error_category=attempt.error,
                parent_execution_id=self.parent_execution_id,
            )
            for number, attempt in enumerate(self.attempts, start=1)
        ]
        events.append(ExecutionEvent(
            *common, "request", self.timestamp, provider, model, self.outcome,
            latency_ms=(self.finished_at - self.started_at) * 1000,
            evaluation=last.evaluation if last else EvaluationObservation(), retried=len(events) > 1,
            fallback=any(event.fallback for event in events),
            error_category=final_error,
            parent_execution_id=self.parent_execution_id,
        ))
        for child in self.children:
            events.extend(child.events())
        return tuple(events)
