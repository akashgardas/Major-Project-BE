from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore, Lock
from time import monotonic

from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, Float, Index, Integer, String, insert, select, union_all,
)
from sqlalchemy.orm import Session

from app.core.database import Base, SessionLocal
from app.orchestration.execution_events import ExecutionEvent
from app.orchestration.model_performance import (
    HISTORY_DAYS, MAX_HISTORY_PER_KIND, ModelKey, ModelPerformance, TokenConsumption, rate,
)
from app.orchestration.tasks import TaskType


class ExecutionLog(Base):
    __tablename__ = "llm_execution_logs"
    __table_args__ = (
        Index("ix_llm_execution_history", "task", "provider", "model", "kind", "timestamp", "id"),
    )

    id = Column(Integer, primary_key=True)
    request_id = Column(String(36), nullable=False, index=True)
    execution_id = Column(String(36), nullable=False, index=True)
    parent_execution_id = Column(String(36), nullable=True)
    task = Column(String(32), nullable=False)
    kind = Column(String(8), nullable=False)
    timestamp = Column(DateTime(timezone=True), nullable=False, index=True)
    provider = Column(String(16), nullable=True)
    model = Column(String(100), nullable=True)
    outcome = Column(String(24), nullable=False)
    attempt_number = Column(Integer, nullable=True)
    latency_ms = Column(Float, nullable=True)
    latency_censored = Column(Boolean, nullable=False)
    prompt_tokens = Column(BigInteger, nullable=True)
    completion_tokens = Column(BigInteger, nullable=True)
    total_tokens = Column(BigInteger, nullable=True)
    reasoning_tokens = Column(BigInteger, nullable=True)
    validation_passed = Column(Boolean, nullable=True)
    evaluation_method = Column(String(40), nullable=True)
    quality_score = Column(Float, nullable=True)
    retried = Column(Boolean, nullable=False)
    fallback = Column(Boolean, nullable=False)
    error_category = Column(String(32), nullable=True)


def store_executions(db: Session, events: Sequence[ExecutionEvent]) -> None:
    """Write a completed batch in the caller's telemetry-only transaction."""
    rows = []
    for event in events:
        usage = event.usage
        rows.append({
            "request_id": event.request_id, "execution_id": event.execution_id,
            "parent_execution_id": event.parent_execution_id, "task": event.task.value, "kind": event.kind,
            "timestamp": event.timestamp, "provider": event.provider, "model": event.model, "outcome": event.outcome,
            "attempt_number": event.attempt_number, "latency_ms": event.latency_ms,
            "latency_censored": event.latency_censored,
            "prompt_tokens": usage.prompt_tokens if usage else None,
            "completion_tokens": usage.completion_tokens if usage else None,
            "total_tokens": usage.total_tokens if usage else None,
            "reasoning_tokens": usage.reasoning_tokens if usage else None,
            "validation_passed": event.evaluation.passed, "evaluation_method": event.evaluation.method,
            "quality_score": event.evaluation.quality_score, "retried": event.retried, "fallback": event.fallback,
            "error_category": event.error_category,
        })
    if rows:
        db.execute(insert(ExecutionLog.__table__), rows)


_NON_RANKING_ERRORS = {"safety_refusal", "local_capacity", "unsupported_request", "deadline_exhausted", "execution_error"}
_ACCEPTED_ATTEMPTS = {"succeeded", "insufficient_context"}


def _aggregate(requests: list[ExecutionLog], attempts: list[ExecutionLog]) -> ModelPerformance:
    validation = [row.validation_passed for row in attempts if row.validation_passed is not None]
    latency = [row.latency_ms for row in attempts if row.latency_ms is not None and not row.latency_censored]
    eligible = [row for row in attempts if row.error_category not in _NON_RANKING_ERRORS]

    def tokens(field: str) -> TokenConsumption:
        values = [value for row in attempts if (value := getattr(row, field)) is not None]
        return TokenConsumption(sum(values) if values else None, len(values))

    return ModelPerformance(
        request_count=len(requests),
        attempt_count=len(attempts),
        success_rate=rate(sum(row.outcome != "failed" for row in requests), len(requests)),
        validation_pass_rate=rate(sum(validation), len(validation)),
        validation_samples=len(validation),
        average_latency_ms=sum(latency) / len(latency) if latency else None,
        latency_samples=len(latency),
        prompt_tokens=tokens("prompt_tokens"), completion_tokens=tokens("completion_tokens"),
        total_tokens=tokens("total_tokens"), reasoning_tokens=tokens("reasoning_tokens"),
        retry_frequency=rate(sum(row.retried for row in requests), len(requests)),
        fallback_frequency=rate(sum(row.fallback for row in requests), len(requests)),
        ranking_samples=len(eligible),
        attempt_success_rate=rate(sum(row.outcome in _ACCEPTED_ATTEMPTS for row in eligible), len(eligible)),
    )


def load_performance(
    db: Session, task: TaskType, models: Sequence[ModelKey], *, now: datetime,
) -> dict[ModelKey, ModelPerformance]:
    """Read bounded, independent windows for each model and event kind in one query."""
    if not models:
        return {}
    cutoff = now - timedelta(days=HISTORY_DAYS)
    windows = [
        select(select(ExecutionLog).where(
            ExecutionLog.task == task.value, ExecutionLog.provider == provider, ExecutionLog.model == model,
            ExecutionLog.kind == kind, ExecutionLog.timestamp >= cutoff, ExecutionLog.timestamp <= now,
        ).order_by(ExecutionLog.timestamp.desc(), ExecutionLog.id.desc()).limit(MAX_HISTORY_PER_KIND).subquery())
        for provider, model in models for kind in ("request", "attempt")
    ]
    records: dict[tuple, list[ExecutionLog]] = {}
    stmt = select(ExecutionLog).from_statement(union_all(*windows))
    for row in db.scalars(stmt):
        records.setdefault((row.provider, row.model, row.kind), []).append(row)
    return {key: _aggregate(records.get((*key, "request"), []), records.get((*key, "attempt"), [])) for key in models}


_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="llm-monitoring")
_queue_slots = BoundedSemaphore(32)


def _submit(work: Callable[[], None]) -> None:
    if not _queue_slots.acquire(blocking=False):
        return
    try:
        _executor.submit(work).add_done_callback(lambda _: _queue_slots.release())
    except RuntimeError:
        _queue_slots.release()


def _persist(events: tuple[ExecutionEvent, ...]) -> None:
    try:
        with SessionLocal.begin() as db:
            store_executions(db, events)
    except Exception:
        # Database or pool failures must neither leak values nor affect educational work.
        return


def publish_executions(events: tuple[ExecutionEvent, ...]) -> None:
    _submit(lambda: _persist(events))


_CACHE_SECONDS = 30
_MAX_CACHE_ENTRIES = 16
_cache_lock = Lock()
_cache: dict[tuple[TaskType, tuple[ModelKey, ...]], tuple[float, dict[ModelKey, ModelPerformance]]] = {}


def recent_performance(task: TaskType, models: tuple[ModelKey, ...]) -> dict[ModelKey, ModelPerformance]:
    """Return fresh cached evidence or request a background refresh."""
    models = tuple(sorted(models))
    key = (task, models)
    with _cache_lock:
        now = monotonic()
        entry = _cache.get(key)
        if entry and now < entry[0]:
            return entry[1]
        expired = now + _CACHE_SECONDS
        if key not in _cache and len(_cache) >= _MAX_CACHE_ENTRIES:
            del _cache[min(_cache, key=lambda candidate: _cache[candidate][0])]
        _cache[key] = (expired, {})

    def refresh() -> None:
        try:
            with SessionLocal() as db:
                metrics = load_performance(db, task, models, now=datetime.now(timezone.utc))
        except Exception:
            return
        with _cache_lock:
            current = _cache.get(key)
            if current and current[0] == expired and monotonic() < expired:
                _cache[key] = (expired, metrics)

    _submit(refresh)
    return {}
