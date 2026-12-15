from dataclasses import dataclass

from app.orchestration.tasks import ProviderName

ModelKey = tuple[ProviderName, str]
MAX_HISTORY_PER_KIND = 100
HISTORY_DAYS = 14


def rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


@dataclass(frozen=True)
class TokenConsumption:
    total: int | None = None
    samples: int = 0


@dataclass(frozen=True)
class ModelPerformance:
    request_count: int = 0
    attempt_count: int = 0
    success_rate: float | None = None
    validation_pass_rate: float | None = None
    validation_samples: int = 0
    average_latency_ms: float | None = None
    latency_samples: int = 0
    prompt_tokens: TokenConsumption = TokenConsumption()
    completion_tokens: TokenConsumption = TokenConsumption()
    total_tokens: TokenConsumption = TokenConsumption()
    reasoning_tokens: TokenConsumption = TokenConsumption()
    retry_frequency: float | None = None
    fallback_frequency: float | None = None
    ranking_samples: int = 0
    attempt_success_rate: float | None = None
