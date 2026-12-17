from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from threading import BoundedSemaphore
from time import monotonic, sleep
from typing import Generic, Protocol, TypeVar

from app.orchestration.evaluator import EvaluationContext, EvaluationResult, evaluate_response
from app.orchestration.execution_events import (
    AttemptObservation, EvaluationObservation, ExecutionEvent, ExecutionTrace, correlation_id, error_category,
)
from app.orchestration.judge import apply_judgment, judge_request
from app.orchestration.router import RoutingDecision, RoutingError
from app.orchestration.tasks import ProviderName, TaskType
from app.rosetta.handler import (
    GenerationError, InvalidGenerationResponse, ProviderError, ProviderTimeout, SafetyRefusal,
    UnsupportedGenerationRequest,
)
from app.rosetta.schemas import GenerationRequest, GenerationResponse, Message

T = TypeVar("T")
_WORKERS = 8
_ATTEMPT_TIMEOUT_SECONDS = 30
_executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="generation")
_worker_slots = BoundedSemaphore(_WORKERS)
_CORRECTIONS = {
    "invalid_json": "Return a complete, valid JSON object in the requested format.",
    "invalid_question_set": "Regenerate the complete set and check every JSON field and constraint, including unique stems.",
    "invalid_roadmap": "Regenerate the whole graph with distinct nodes, valid hierarchy and ordered, reachable prerequisite paths.",
    "invalid_lesson": "Regenerate the complete lesson JSON, including all required fields and bounded section lengths.",
    "missing_citation": "Use a retrieved source number for each supported claim, or say the supplied context is insufficient.",
    "invalid_citation": "Use only reference numbers present in the retrieved material.",
    "invalid_search_query": "Return a single short search query with no commentary.",
}
_DEFAULT_CORRECTION = "Provide a complete response to the original task in the requested format."
_ROUTING_CORRECTION = max((*_CORRECTIONS.values(), _DEFAULT_CORRECTION), key=len)
_NO_JUDGE = {TaskType.QUERY_REWRITE, TaskType.RESPONSE_JUDGMENT}


class Router(Protocol):
    def __call__(
        self, task: TaskType, request: GenerationRequest, *, provider: ProviderName | None = None,
    ) -> RoutingDecision: ...


Executor = Callable[[ProviderName, str, GenerationRequest, float], GenerationResponse]


class ConvergenceError(GenerationError):
    def __init__(self, message: str, *, attempts: tuple[ProviderName, ...], evaluation: EvaluationResult | None):
        super().__init__(message)
        self.attempts = attempts
        self.evaluation = evaluation


class ConvergenceSafetyError(ConvergenceError):
    """The operation must stop without sending its input to another provider."""


class _WorkerWaitTimeout(ProviderTimeout):
    """The caller exhausted its allotted wait for the SDK worker."""


@dataclass(frozen=True)
class ConvergencePolicy:
    max_attempts: int = 3
    deadline_seconds: float = 45
    judge_enabled: bool = False


@dataclass
class GenerationBudget:
    """Request-local budget shared by generation stages of one educational operation."""

    deadline: float
    remaining_attempts: int
    allow_judge: bool = True
    request_id: str = field(default_factory=correlation_id)

    @classmethod
    def start(cls, policy: ConvergencePolicy) -> "GenerationBudget":
        return cls(monotonic() + policy.deadline_seconds, policy.max_attempts)


@dataclass(frozen=True)
class ConvergenceResult(Generic[T]):
    response: GenerationResponse
    evaluation: EvaluationResult
    parsed: T | None
    attempts: tuple[ProviderName, ...]
    judge_calls: int


def _timed_call(
    execute: Executor, attempt: AttemptObservation, request: GenerationRequest, timeout: float,
) -> GenerationResponse:
    def call() -> GenerationResponse:
        attempt.started_at = monotonic()
        try:
            return execute(attempt.provider, attempt.model, request, timeout)
        finally:
            attempt.finished_at = monotonic()

    if not _worker_slots.acquire(blocking=False):
        attempt.error = "local_capacity"
        raise ProviderError("Generation capacity is temporarily unavailable", status_code=503)
    try:
        future = _executor.submit(call)
    except RuntimeError:
        _worker_slots.release()
        attempt.error = "local_capacity"
        raise ProviderError("Generation capacity is temporarily unavailable", status_code=503) from None
    # Keep the slot occupied until the SDK call actually ends, even after caller timeout.
    future.add_done_callback(lambda _: _worker_slots.release())
    try:
        response = future.result(timeout=timeout)
    except FutureTimeout:
        attempt.timed_out_at = monotonic()
        attempt.error = "attempt_timeout"
        future.cancel()
        raise _WorkerWaitTimeout("Generation attempt timed out") from None
    except GenerationError as error:
        attempt.error = error_category(error)
        attempt.usage = error.usage
        if isinstance(error, SafetyRefusal):
            attempt.outcome = "refused"
        raise
    except Exception:
        attempt.error = "execution_error"
        raise
    attempt.usage = response.usage
    return response


def _with_correction(request: GenerationRequest, correction: str) -> GenerationRequest:
    return request.model_copy(update={"messages": [Message(role="system", content=correction), *request.messages]})


def converge(
    task: TaskType, request: GenerationRequest, *, route: Router, execute: Executor,
    policy: ConvergencePolicy = ConvergencePolicy(), provider: ProviderName | None = None,
    context: EvaluationContext = EvaluationContext(), parse: Callable[[str], T] | None = None,
    budget: GenerationBudget | None = None,
    monitor: Callable[[tuple[ExecutionEvent, ...]], None] | None = None,
) -> ConvergenceResult[T]:
    trace = ExecutionTrace(task, budget.request_id if budget is not None else correlation_id())
    try:
        return _converge(
            task, request, route=route, execute=execute, policy=policy, provider=provider,
            context=context, parse=parse, budget=budget, trace=trace,
        )
    except RoutingError:
        trace.error = "routing_unavailable"
        raise
    except ConvergenceError:
        raise
    except Exception:
        trace.fail_unexpectedly()
        raise
    finally:
        if monitor is not None:
            try:
                trace.finish()
                monitor(trace.events())
            except Exception:
                # Observability must never change a generation result or mask its original error.
                pass


def _converge(
    task: TaskType, request: GenerationRequest, *, route: Router, execute: Executor,
    policy: ConvergencePolicy, provider: ProviderName | None, context: EvaluationContext,
    parse: Callable[[str], T] | None, budget: GenerationBudget | None, trace: ExecutionTrace,
) -> ConvergenceResult[T]:
    if task == TaskType.RESPONSE_JUDGMENT:
        raise RoutingError("Judgments must use direct provider execution")
    if task == TaskType.QUERY_REWRITE:
        # A rewrite inside RAG is optional and leaves at least one attempt for the answer.
        stage_limit = min(1, budget.remaining_attempts - 1) if budget is not None else 2
    else:
        stage_limit = policy.max_attempts
    budget = budget if budget is not None else GenerationBudget.start(policy)
    deadline = budget.deadline
    max_attempts = min(stage_limit, budget.remaining_attempts)
    if max_attempts <= 0 or deadline <= monotonic():
        trace.error = "budget_exhausted"
        raise ConvergenceError("Generation budget exhausted", attempts=(), evaluation=None)
    decision = route(task, _with_correction(request, _ROUTING_CORRECTION), provider=provider)
    trace.selected = (decision.provider, decision.model)
    candidates = [(decision.provider, decision.model), *((m.provider, m.model) for m in decision.alternatives)]
    candidate = 0
    tried_current = 0
    attempts: list[ProviderName] = []
    judge_calls = 0
    current_request = request
    evaluation = None

    for _ in range(max_attempts):
        remaining = deadline - monotonic()
        if remaining <= 0:
            if not attempts:
                trace.error = "deadline_exhausted"
            break
        if candidate >= len(candidates):
            break
        selected, model = candidates[candidate]
        budget.remaining_attempts -= 1
        attempts.append(selected)
        tried_current += 1
        observation = trace.attempt(selected, model)

        try:
            response = _timed_call(execute, observation, current_request, min(_ATTEMPT_TIMEOUT_SECONDS, remaining))
        except SafetyRefusal:
            raise ConvergenceSafetyError(
                "The model blocked the response", attempts=tuple(attempts), evaluation=None,
            ) from None
        except ProviderError as error:
            if isinstance(error, _WorkerWaitTimeout) and remaining <= _ATTEMPT_TIMEOUT_SECONDS:
                break
            status = error.status_code
            transient = isinstance(error, ProviderTimeout) or status in {None, 408, 500, 502, 503, 504}
            unavailable = status in {401, 403, 404, 429}
            if not (transient or unavailable):
                break
            if candidate + 1 < len(candidates):
                candidate += 1
                tried_current = 0
            elif unavailable or isinstance(error, ProviderTimeout):
                break
            if len(attempts) < max_attempts:
                sleep(max(0, min(0.1 * len(attempts), 0.25, deadline - monotonic())))
            continue
        except InvalidGenerationResponse:
            response = GenerationResponse(text="", model=model, finish_reason="error")
        except (RoutingError, UnsupportedGenerationRequest):
            observation.error = "unsupported_request"
            candidate += 1
            tried_current = 0
            continue
        except GenerationError:
            break

        if monotonic() >= deadline:
            observation.error = observation.error or "deadline_exhausted"
            break
        evaluation, parsed = evaluate_response(task, request, response, context=context, parse=parse)
        if (evaluation.accepted and evaluation.disposition == "answer"
                and policy.judge_enabled and budget.allow_judge and task not in _NO_JUDGE):
            evaluation, spent = _judge(
                task, request, response, evaluation, route, execute, selected, deadline, trace,
            )
            judge_calls += spent
        observation.evaluated(evaluation)
        if monotonic() >= deadline:
            trace.error = "deadline_exhausted"
            break
        if evaluation.accepted:
            trace.outcome = observation.outcome
            return ConvergenceResult(response, evaluation, parsed, tuple(attempts), judge_calls)
        if evaluation.disposition == "refusal" or "judge_safety_refusal" in evaluation.failures:
            raise ConvergenceSafetyError(
                "The model blocked the response", attempts=tuple(attempts), evaluation=evaluation,
            )
        if not evaluation.retry_eligible:
            break

        failure = evaluation.failures[0]
        feedback = _CORRECTIONS.get(failure, _DEFAULT_CORRECTION)
        current_request = _with_correction(request, feedback)
        if tried_current >= 2 and candidate + 1 < len(candidates):
            candidate += 1
            tried_current = 0

    raise ConvergenceError(
        "No valid response was produced within the generation budget",
        attempts=tuple(attempts), evaluation=evaluation,
    )


def _judge(
    task: TaskType, request: GenerationRequest, response: GenerationResponse, evaluation: EvaluationResult,
    route: Router, execute: Executor, author: ProviderName, deadline: float, trace: ExecutionTrace,
) -> tuple[EvaluationResult, int]:
    child = ExecutionTrace(TaskType.RESPONSE_JUDGMENT, trace.request_id, parent_execution_id=trace.execution_id)
    trace.children.append(child)
    try:
        return _run_judge(task, request, response, evaluation, route, execute, author, deadline, child)
    except Exception:
        child.fail_unexpectedly()
        raise
    finally:
        child.finish()


def _run_judge(
    task: TaskType, request: GenerationRequest, response: GenerationResponse, evaluation: EvaluationResult,
    route: Router, execute: Executor, author: ProviderName, deadline: float, trace: ExecutionTrace,
) -> tuple[EvaluationResult, int]:
    judgment_request = judge_request(task, request, response)
    try:
        decision = route(TaskType.RESPONSE_JUDGMENT, judgment_request)
    except RoutingError:
        trace.error = "routing_unavailable"
        return replace(evaluation, judge_status="unavailable"), 0
    provider, model = decision.provider, decision.model
    if provider == author:
        for alternative in decision.alternatives:
            if alternative.provider != author:
                provider, model = alternative.provider, alternative.model
                break
    trace.selected = (provider, model)
    remaining = deadline - monotonic()
    if remaining <= 0:
        trace.error = "deadline_exhausted"
        return replace(evaluation, judge_status="unavailable"), 0
    attempt = trace.attempt(provider, model)
    try:
        judgment = _timed_call(execute, attempt, judgment_request, min(8, remaining))
        if judgment.finish_reason in {"refusal", "content_filter"}:
            raise SafetyRefusal("The judge blocked the response")
        result = apply_judgment(task, evaluation, judgment)
    except SafetyRefusal:
        attempt.outcome, attempt.error = "refused", "safety_refusal"
        return replace(
            evaluation, accepted=False, failures=("judge_safety_refusal",),
            retry_eligible=False, judge_status="unavailable",
        ), 1
    except GenerationError:
        return replace(evaluation, judge_status="unavailable"), 1
    except ValueError:
        attempt.evaluation = EvaluationObservation(False, "judge_rubric_schema")
        attempt.error = "validation_failed"
        return replace(evaluation, judge_status="unavailable"), 1
    attempt.evaluation = EvaluationObservation(True, "judge_rubric_schema")
    trace.outcome = attempt.outcome = "succeeded"
    return result, 1
