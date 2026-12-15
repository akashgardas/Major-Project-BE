from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from app.orchestration.model_registry import ModelSpec
from app.orchestration.model_performance import ModelKey, ModelPerformance
from app.orchestration.tasks import TASK_POLICIES, ProviderName, TaskType
from app.rosetta.handler import GenerationError
from app.rosetta.schemas import GenerationRequest


class RoutingError(GenerationError):
    pass


@dataclass(frozen=True)
class RoutingDecision:
    provider: ProviderName
    model: str
    reason: str
    alternatives: tuple[ModelSpec, ...]


PerformanceLookup = Callable[[TaskType, tuple[ModelKey, ...]], Mapping[ModelKey, ModelPerformance]]


def _rank_by_performance(
    task: TaskType, compatible: list[ModelSpec], lookup: PerformanceLookup, minimum: int,
) -> str:
    keys = tuple((model.provider, model.model) for model in compatible)
    try:
        metrics = lookup(task, keys)
    except Exception:
        metrics = {}
    rows = [metrics.get(key, ModelPerformance()) for key in keys]
    if any(row.ranking_samples < minimum or row.attempt_success_rate is None for row in rows):
        return "Compatible models have insufficient recent attempt evidence. Configured order applies."
    compare_validation = all(row.validation_samples >= minimum and row.validation_pass_rate is not None for row in rows)
    compare_latency = all(row.latency_samples >= minimum and row.average_latency_ms is not None for row in rows)

    def score(model: ModelSpec) -> tuple:
        row = metrics[(model.provider, model.model)]
        return (
            -row.attempt_success_rate,
            -row.validation_pass_rate if compare_validation else 0,
            row.average_latency_ms if compare_latency else 0,
        )

    # Stable sorting keeps the configured order for complete ties.
    compatible.sort(key=score)
    first = compatible[0]
    row = metrics[(first.provider, first.model)]
    parts = [f"{row.attempt_success_rate:.1%} accepted attempts across {row.ranking_samples} eligible samples"]
    if compare_validation:
        parts.append(f"{row.validation_pass_rate:.1%} validation pass rate")
    if compare_latency:
        parts.append(f"{row.average_latency_ms:.0f} ms mean execution latency")
    return f"Recent {task.value} metrics rank {first.provider}/{first.model} first ({', '.join(parts)})."


def select_model(
    task: TaskType,
    request: GenerationRequest,
    registry: Sequence[ModelSpec],
    *,
    provider_order: Mapping[TaskType, tuple[ProviderName, ...]] | None = None,
    provider: ProviderName | None = None,
    min_input_tokens: int = 0,
    performance_lookup: PerformanceLookup | None = None,
    performance_min_samples: int = 10,
) -> RoutingDecision:
    policy = TASK_POLICIES[task]
    if policy.requires_json and request.response_format != "json_object":
        raise RoutingError("This educational task requires JSON object output")

    order = (provider,) if provider else (provider_order or {}).get(task, policy.provider_order)
    # Use UTF-8 bytes and a framing allowance as a local sizing heuristic.
    prompt_size = sum(len(message.content.encode("utf-8")) + 16 for message in request.messages)
    input_tokens = max(min_input_tokens, prompt_size)
    parameters = request.generation.model_dump(exclude_none=True).keys()
    requested_output = request.generation.max_tokens
    stop_count = len(request.generation.stop_sequences or [])
    compatible = []
    for candidate in registry:
        if candidate.provider not in order or not candidate.configured or not candidate.free_tier_eligible:
            continue
        if not policy.capabilities <= candidate.capabilities or not parameters <= candidate.generation_parameters:
            continue
        if request.response_format == "json_object" and not candidate.supports_json:
            continue
        if stop_count > candidate.max_stop_sequences:
            continue
        output_tokens = requested_output or candidate.max_output_tokens
        if output_tokens > candidate.max_output_tokens:
            continue
        if candidate.input_token_limit is not None and input_tokens > candidate.input_token_limit:
            continue
        if candidate.context_window is not None and input_tokens + output_tokens > candidate.context_window:
            continue
        if candidate.input_token_limit is None and candidate.context_window is None:
            continue
        compatible.append(candidate)

    if not compatible:
        raise RoutingError(f"No configured free-tier model supports the {task.value} request")
    compatible.sort(key=lambda candidate: (order.index(candidate.provider), candidate.model))
    performance_reason = None
    if performance_lookup is not None and provider is None and len(compatible) > 1:
        performance_reason = _rank_by_performance(task, compatible, performance_lookup, performance_min_samples)
    selected, *alternatives = compatible
    if provider:
        reason = f"Explicit provider {provider} satisfies the task and request requirements"
    elif performance_reason is not None:
        reason = performance_reason
    elif selected.provider == order[0]:
        reason = f"Preferred provider for {task.value} satisfies the request requirements"
    else:
        reason = f"Higher-priority providers for {task.value} are unconfigured or incompatible"
    return RoutingDecision(selected.provider, selected.model, reason, tuple(alternatives))
