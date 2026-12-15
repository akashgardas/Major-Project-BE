from dataclasses import dataclass, replace

from app.orchestration.tasks import Capability, ProviderName

GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"

_COMMON_PARAMETERS = frozenset({"temperature", "top_p", "max_tokens", "stop_sequences", "seed"})


@dataclass(frozen=True)
class ModelSpec:
    provider: ProviderName
    model: str
    max_output_tokens: int
    max_stop_sequences: int
    input_token_limit: int | None = None
    context_window: int | None = None
    capabilities: frozenset[Capability] = frozenset({Capability.TEXT, Capability.CONVERSATION})
    supports_json: bool = True
    generation_parameters: frozenset[str] = _COMMON_PARAMETERS
    free_tier_eligible: bool = True
    configured: bool = False


# Published limits, restricted to capabilities exposed by the LearnSphere adapters.
_CATALOG = {
    spec.model: spec
    for spec in (
        ModelSpec("gemini", GEMINI_DEFAULT_MODEL, 65_536, 5, input_token_limit=1_048_576),
        ModelSpec("groq", "openai/gpt-oss-20b", 65_536, 4, context_window=131_072),
        ModelSpec("groq", "openai/gpt-oss-120b", 65_536, 4, context_window=131_072),
        ModelSpec("groq", "qwen/qwen3.8-27b", 16_384, 4, context_window=131_072),
    )
}


def find_model(provider: ProviderName, model: str | None) -> ModelSpec | None:
    if provider == "gemini" and model:
        model = model.removeprefix("models/")
    entry = _CATALOG.get(model)
    if entry is not None and entry.provider == provider:
        return entry
    return None


def build_model_registry(
    *, gemini_model: str, gemini_configured: bool, groq_model: str | None, groq_configured: bool,
) -> tuple[ModelSpec, ...]:
    registry = []
    for provider, model, configured in (
        ("gemini", gemini_model, gemini_configured),
        ("groq", groq_model, groq_configured),
    ):
        entry = find_model(provider, model)
        if configured and model is not None and entry is not None:
            registry.append(replace(entry, model=model, configured=True))
    return tuple(registry)
