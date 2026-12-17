import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from google.genai.types import GenerateContentResponse
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.orchestration import execution_store
from app.orchestration.convergence import ConvergenceError, ConvergencePolicy, GenerationBudget, converge
from app.orchestration.execution_events import EvaluationObservation, ExecutionEvent
from app.orchestration.execution_store import ExecutionLog, load_performance, recent_performance, store_executions
from app.orchestration.model_performance import MAX_HISTORY_PER_KIND, ModelPerformance, TokenConsumption
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL, build_model_registry
from app.orchestration.router import RoutingError, select_model
from app.orchestration.tasks import Capability, TaskType
from app.rosetta.gemini import GeminiProvider
from app.rosetta.groq import GroqProvider
from app.rosetta.handler import GenerationHandler, ProviderError, SafetyRefusal
from app.rosetta.schemas import GenerationRequest, GenerationResponse, TokenUsage
from app.services.llm_service import route_generation

GEMINI = ("gemini", GEMINI_DEFAULT_MODEL)
GROQ = ("groq", "openai/gpt-oss-20b")
MODELS = build_model_registry(gemini_model=GEMINI[1], gemini_configured=True,
                              groq_model=GROQ[1], groq_configured=True)
TASK = TaskType.TUTOR_EXPLANATION
SECRET = "Private notes for Student Name, student@example.edu, Bearer test-secret"
REQUEST = GenerationRequest(messages=[{"role": "user", "content": SECRET}])


def route(task, request, *, provider=None):
    return select_model(task, request, MODELS, provider=provider)


def reply(text="An educational answer.", **kwargs):
    return GenerationResponse(text=text, model=SECRET, finish_reason="stop", **kwargs)


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'telemetry.db').as_posix()}")
    ExecutionLog.__table__.create(engine)
    try:
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()


@pytest.fixture
def save(database):
    def persist(events):
        store_executions(database, events)
        database.commit()
    return persist


def logs(database, kind):
    return database.scalars(select(ExecutionLog).where(ExecutionLog.kind == kind).order_by(ExecutionLog.id)).all()


def test_success_logs_distinct_attempt_and_request_with_no_sensitive_values(database, save):
    actual = reply(SECRET, usage=TokenUsage(prompt_tokens=12, total_tokens=15))
    result = converge(TASK, REQUEST, route=route, execute=Mock(return_value=actual), monitor=save)
    assert result.response == actual
    attempt, = logs(database, "attempt")
    summary, = logs(database, "request")
    assert UUID(attempt.request_id) == UUID(summary.request_id)
    assert UUID(attempt.execution_id) == UUID(summary.execution_id)
    assert (attempt.task, attempt.provider, attempt.model, attempt.attempt_number) == (TASK.value, *GEMINI, 1)
    assert attempt.outcome == summary.outcome == "succeeded"
    assert attempt.latency_ms is not None and summary.latency_ms >= attempt.latency_ms >= 0
    assert not attempt.latency_censored and not attempt.retried and not attempt.fallback
    assert attempt.validation_passed and attempt.evaluation_method == "local_validation"
    assert attempt.quality_score is None
    assert (attempt.prompt_tokens, attempt.completion_tokens, attempt.total_tokens) == (12, None, 15)
    assert summary.total_tokens is None
    for row in (attempt, summary):
        assert SECRET not in repr([getattr(row, column.name) for column in ExecutionLog.__table__.columns])


def test_retry_fallback_and_aggregation_use_attempt_and_primary_request_denominators(database, save):
    execute = Mock(side_effect=[
        reply("", usage=TokenUsage(prompt_tokens=0)), ProviderError(SECRET, status_code=429), reply(),
    ])
    result = converge(TASK, REQUEST, execute=execute, route=route, monitor=save)
    assert result.attempts == ("gemini", "gemini", "groq")
    attempts = logs(database, "attempt")
    assert [(row.attempt_number, row.retried, row.fallback, row.error_category) for row in attempts] == [
        (1, False, False, "validation_failed"),
        (2, True, False, "rate_limited"),
        (3, True, True, None),
    ]
    assert [row.validation_passed for row in attempts] == [False, None, True]
    assert attempts[1].prompt_tokens is None
    gemini, groq = load_performance(database, TASK, (GEMINI, GROQ), now=datetime.now(timezone.utc)).values()
    assert gemini.request_count == 1 and gemini.success_rate == 1
    assert gemini.attempt_count == 2 and gemini.attempt_success_rate == 0
    assert gemini.validation_samples == 1 and gemini.validation_pass_rate == 0
    assert gemini.average_latency_ms == (attempts[0].latency_ms + attempts[1].latency_ms) / 2
    assert gemini.retry_frequency == gemini.fallback_frequency == 1
    assert gemini.prompt_tokens == TokenConsumption(0, 1)
    assert gemini.completion_tokens == TokenConsumption()
    assert groq.request_count == 0 and groq.success_rate is None and groq.fallback_frequency is None
    assert groq.attempt_count == 1 and groq.attempt_success_rate == 1 and groq.validation_pass_rate == 1
    assert groq.total_tokens == TokenConsumption()


def test_no_attempt_failures_and_safety_blocks_keep_validation_unknown(database, save):
    with pytest.raises(RoutingError):
        converge(TASK, REQUEST, execute=Mock(), route=Mock(side_effect=RoutingError(SECRET)), monitor=save)
    with pytest.raises(ConvergenceError):
        converge(TASK, REQUEST, execute=Mock(), route=route, monitor=save,
                 budget=GenerationBudget.start(ConvergencePolicy(max_attempts=0)))
    with pytest.raises(ConvergenceError):
        converge(TASK, REQUEST, execute=Mock(side_effect=SafetyRefusal(SECRET, usage=TokenUsage(prompt_tokens=9))),
                 route=route, monitor=save)
    assert [(row.error_category, row.provider, row.outcome) for row in logs(database, "request")] == [
        ("routing_unavailable", None, "failed"), ("budget_exhausted", None, "failed"),
        ("safety_refusal", GEMINI[0], "failed"),
    ]
    attempt, = logs(database, "attempt")
    assert attempt.validation_passed is None and attempt.outcome == "refused" and attempt.prompt_tokens == 9
    model = load_performance(database, TASK, (GEMINI,), now=datetime.now(timezone.utc))[GEMINI]
    assert model.ranking_samples == 0 and model.attempt_success_rate is None


def test_deadline_records_observed_latency_without_treating_it_as_completed(database, save):
    release = Event()

    def execute(*_):
        release.wait(timeout=2)
        return reply(usage=TokenUsage(total_tokens=999))

    try:
        with pytest.raises(ConvergenceError):
            converge(TASK, REQUEST, execute=execute, route=route, monitor=save,
                     policy=ConvergencePolicy(deadline_seconds=0.1))
        attempt, = logs(database, "attempt")
        assert attempt.latency_censored and attempt.error_category == "attempt_timeout"
        assert attempt.latency_ms > 0 and attempt.total_tokens is None
        model = load_performance(database, TASK, (GEMINI,), now=datetime.now(timezone.utc))[GEMINI]
        assert model.latency_samples == 0 and model.average_latency_ms is None
    finally:
        release.set()


def test_shared_generation_budget_correlates_stages_and_judge_scores_only_the_answer(database, save):
    budget = GenerationBudget.start(ConvergencePolicy())
    ratings = {"relevance": 2, "correctness": 2, "clarity": 2, "completeness": 1, "groundedness": None}
    converge(TaskType.QUERY_REWRITE, REQUEST, execute=Mock(return_value=reply("educational search terms")),
             route=route, monitor=save, budget=budget)
    converge(TASK, REQUEST, execute=Mock(side_effect=[reply(), reply(json.dumps(ratings))]),
             route=route, monitor=save, budget=budget, policy=ConvergencePolicy(judge_enabled=True))
    rewrite, answer, judge = logs(database, "request")
    assert rewrite.request_id == answer.request_id == judge.request_id == budget.request_id
    assert len({rewrite.execution_id, answer.execution_id, judge.execution_id}) == 3
    assert judge.parent_execution_id == answer.execution_id
    assert (judge.task, judge.provider, judge.model) == (TaskType.RESPONSE_JUDGMENT.value, *GROQ)
    assert judge.validation_passed and judge.quality_score is None
    assert judge.evaluation_method == "judge_rubric_schema"
    assert rewrite.quality_score is None
    assert answer.quality_score == 0.875 and answer.evaluation_method == "local_validation_and_llm_rubric"


def test_missing_and_partial_usage_preserve_provider_reported_fields():
    sdk = Mock()
    handler = GenerationHandler(model=GEMINI[1], provider=GeminiProvider(sdk))
    sdk.models.generate_content.return_value = GenerateContentResponse(
        candidates=[{"content": {"role": "model", "parts": [{"text": "Example"}]}, "finish_reason": "STOP"}],
        usage_metadata={"prompt_token_count": 6},
    )
    assert handler.generate(REQUEST).usage == TokenUsage(prompt_tokens=6)
    sdk.models.generate_content.return_value = GenerateContentResponse(
        prompt_feedback={"block_reason": "SAFETY"}, usage_metadata={"prompt_token_count": 7},
    )
    with pytest.raises(SafetyRefusal) as blocked:
        handler.generate(REQUEST)
    assert blocked.value.usage == TokenUsage(prompt_tokens=7)

    response = {
        "model": GROQ[1], "choices": [{"index": 0, "message": {"role": "assistant", "content": "Example"},
                                       "finish_reason": "stop"}],
    }
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as client:
        handler = GenerationHandler(model=GROQ[1], provider=GroqProvider(
            model=GROQ[1], api_key=SecretStr("mock-key"), client=client,
        ))
        assert handler.generate(REQUEST).usage is None
        response["usage"] = {"completion_tokens": 0, "completion_tokens_details": {"reasoning_tokens": 0}}
        assert handler.generate(REQUEST).usage == TokenUsage(completion_tokens=0, reasoning_tokens=0)


def test_statistical_window_is_bounded_by_count_age_and_task(database, save):
    now = datetime.now(timezone.utc)
    event = ExecutionEvent(str(uuid4()), str(uuid4()), TASK, "attempt", now - timedelta(seconds=1),
                           *GEMINI, "succeeded", evaluation=EvaluationObservation(True, "local_validation"))
    omitted = replace(event, timestamp=now - timedelta(seconds=2), outcome="failed")
    expired = replace(event, timestamp=now - timedelta(days=15), provider=GROQ[0], model=GROQ[1])
    save([omitted, expired, replace(expired, timestamp=now, task=TaskType.RAG_RESPONSE),
          *([event] * MAX_HISTORY_PER_KIND)])
    metrics = load_performance(database, TASK, (GEMINI, GROQ), now=now)
    assert metrics[GEMINI].attempt_count == MAX_HISTORY_PER_KIND and metrics[GEMINI].attempt_success_rate == 1
    assert metrics[GROQ] == ModelPerformance()


def test_ranking_requires_evidence_and_keeps_preference_order_on_ties():
    strong = ModelPerformance(attempt_success_rate=0.9, ranking_samples=10)
    weak = ModelPerformance(attempt_success_rate=0.4, ranking_samples=10)
    lookup = Mock(return_value={GEMINI: weak, GROQ: strong})
    result = select_model(TASK, REQUEST, MODELS, performance_lookup=lookup)
    assert result.provider == "groq" and [model.provider for model in result.alternatives] == ["gemini"]
    assert "90.0%" in result.reason
    lookup.assert_called_once_with(TASK, (GEMINI, GROQ))
    lookup.return_value[GROQ] = replace(strong, ranking_samples=9)
    result = select_model(TASK, REQUEST, MODELS, performance_lookup=lookup)
    assert result.provider == "gemini" and "insufficient" in result.reason
    lookup.return_value = {GEMINI: strong, GROQ: strong}
    assert select_model(TASK, REQUEST, MODELS, performance_lookup=lookup).provider == "gemini"


def test_routing_preserves_capability_free_tier_and_explicit_provider_filters():
    lookup = Mock(side_effect=AssertionError("Ineligible alternatives must not trigger a lookup"))
    for other in (
        replace(MODELS[1], free_tier_eligible=False),
        replace(MODELS[1], capabilities=frozenset({Capability.TEXT})),
    ):
        decision = select_model(TASK, REQUEST, (MODELS[0], other), performance_lookup=lookup)
        assert decision.provider == "gemini" and decision.alternatives == ()
    decision = select_model(TASK, REQUEST, MODELS, provider="gemini", performance_lookup=lookup)
    assert decision.provider == "gemini" and decision.alternatives == ()
    assert select_model(TASK, REQUEST, MODELS, performance_lookup=Mock(side_effect=OSError)).provider == "gemini"
    lookup.assert_not_called()


def test_ranking_uses_validation_and_latency_only_with_comparable_samples():
    baseline = ModelPerformance(attempt_success_rate=0.9, ranking_samples=10, validation_pass_rate=0.9,
                                validation_samples=10, average_latency_ms=100, latency_samples=10)
    evidence = {GEMINI: baseline, GROQ: replace(baseline, average_latency_ms=50)}
    lookup = Mock(return_value=evidence)
    assert select_model(TASK, REQUEST, MODELS, performance_lookup=lookup).provider == "groq"
    evidence[GROQ] = replace(evidence[GROQ], latency_samples=9)
    assert select_model(TASK, REQUEST, MODELS, performance_lookup=lookup).provider == "gemini"
    evidence[GROQ] = replace(evidence[GROQ], validation_pass_rate=1.0)
    assert select_model(TASK, REQUEST, MODELS, performance_lookup=lookup).provider == "groq"


def test_config_opt_in_uses_task_metrics_and_cache_limits_work(monkeypatch):
    from app.core.config import settings

    stats = {GEMINI: ModelPerformance(ranking_samples=10, attempt_success_rate=0.4),
             GROQ: ModelPerformance(ranking_samples=10, attempt_success_rate=0.9)}
    monkeypatch.setenv("GOOGLE_API_KEY", "mock-key")
    monkeypatch.setenv("LLM_MODEL", GEMINI[1])
    monkeypatch.setattr(settings, "GROQ_API_KEY", SecretStr("mock-key"))
    monkeypatch.setattr(settings, "GROQ_MODEL", GROQ[1])
    monkeypatch.setattr(settings, "LLM_TASK_PROVIDER_ORDER", {})
    monkeypatch.setattr(settings, "LLM_PERFORMANCE_MIN_SAMPLES", 10)
    queued = []
    clock = [0.0]
    monkeypatch.setattr(execution_store, "_cache", {})
    monkeypatch.setattr(execution_store, "_submit", queued.append)
    monkeypatch.setattr(execution_store, "monotonic", lambda: clock[0])
    monkeypatch.setattr(execution_store, "SessionLocal", Mock(return_value=nullcontext(None)))
    load = Mock(return_value=stats)
    monkeypatch.setattr(execution_store, "load_performance", load)
    assert route_generation(TASK, REQUEST).provider == "gemini"
    assert queued == []
    monkeypatch.setattr(settings, "LLM_PERFORMANCE_ROUTING_ENABLED", True)
    assert route_generation(TASK, REQUEST).provider == "gemini"
    assert recent_performance(TASK, (GROQ, GEMINI)) == {}
    fetch, = queued
    fetch()
    assert route_generation(TASK, REQUEST).provider == "groq"
    load.assert_called_once()
    clock[0] = 31.0
    assert route_generation(TASK, REQUEST).provider == "gemini"
    assert len(queued) == 2
    load.side_effect = OSError("Telemetry read failed")
    queued[1]()
    assert route_generation(TASK, REQUEST).provider == "gemini"


def test_monitoring_and_database_failures_preserve_generation_results(monkeypatch):
    scheduler = []
    broken = Mock(side_effect=OSError(SECRET))
    monkeypatch.setattr(execution_store, "_submit", scheduler.append)
    monkeypatch.setattr(execution_store, "SessionLocal", Mock(begin=broken))
    result = converge(TASK, REQUEST, execute=Mock(return_value=reply()), route=route,
                      monitor=execution_store.publish_executions)
    assert result.response.text == reply().text
    broken.assert_not_called()
    work, = scheduler
    work()
    broken.assert_called_once()
    mock_sink = Mock(side_effect=RuntimeError(SECRET))
    assert converge(TASK, REQUEST, execute=Mock(return_value=reply()), route=route, monitor=mock_sink).evaluation.accepted
    with pytest.raises(ConvergenceError, match="No valid response"):
        converge(TASK, REQUEST, execute=Mock(return_value=reply("")), route=route, monitor=mock_sink)
