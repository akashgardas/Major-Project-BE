import os
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import TypeVar

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, BaseMessage

from app.core.config import settings
from app.orchestration.convergence import ConvergencePolicy, ConvergenceResult, GenerationBudget, converge
from app.orchestration.evaluator import EvaluationContext
from app.orchestration.execution_store import publish_executions, recent_performance
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL, build_model_registry, find_model
from app.orchestration.router import RoutingDecision, RoutingError, select_model
from app.orchestration.tasks import ProviderName, TaskType
from app.rosetta.gemini import GeminiProvider
from app.rosetta.groq import GroqProvider
from app.rosetta.handler import GenerationError, GenerationHandler, UnsupportedGenerationRequest
from app.rosetta.schemas import GenerationOptions, GenerationRequest, GenerationResponse, Message, ResponseFormat

load_dotenv()

Prompt = str | Sequence[BaseMessage]
T = TypeVar("T")


def build_request(
    prompt: Prompt, *, response_format: ResponseFormat = "text", generation: GenerationOptions | None = None,
) -> GenerationRequest:
    if isinstance(prompt, str):
        messages = [Message(role="user", content=prompt)]
    else:
        roles = {"system": "system", "human": "user", "ai": "assistant"}
        messages = []
        for message in prompt:
            role = roles.get(message.type)
            if role is None or not isinstance(message.content, str):
                raise UnsupportedGenerationRequest("Only system, user and assistant text messages are supported")
            messages.append(Message(role=role, content=message.content))
    return GenerationRequest(
        messages=messages, response_format=response_format, generation=generation or GenerationOptions(),
    )


class RosettaLLM:
    """Keep the text prompt and LangChain message calls used by LearnSphere."""

    def __init__(self, handler: GenerationHandler):
        self.handler = handler

    def invoke(
        self,
        prompt: Prompt,
        *,
        response_format: ResponseFormat = "text",
    ) -> AIMessage:
        response = self.handler.generate(build_request(prompt, response_format=response_format))
        return AIMessage(content=response.text)


@lru_cache(maxsize=2)
def get_llm(provider: ProviderName = "gemini") -> RosettaLLM:
    if provider == "gemini":
        model = os.getenv("LLM_MODEL", GEMINI_DEFAULT_MODEL)
        entry = find_model(provider, model)
        if entry is None or not entry.free_tier_eligible:
            raise RoutingError("LLM_MODEL must be a supported Gemini free-tier model")
        return RosettaLLM(GenerationHandler(
            model=model,
            provider=GeminiProvider.from_environment(),
        ))
    if provider == "groq":
        groq = GroqProvider(model=settings.GROQ_MODEL, api_key=settings.GROQ_API_KEY)
        return RosettaLLM(GenerationHandler(model=groq.model, provider=groq))
    raise UnsupportedGenerationRequest("Unknown generation provider")


def get_generation_handler(provider: ProviderName = "gemini") -> GenerationHandler:
    if provider == "gemini":
        return get_llm().handler
    return get_llm(provider).handler


def route_generation(
    task: TaskType, request: GenerationRequest, *, provider: ProviderName | None = None,
    min_input_tokens: int = 0,
) -> RoutingDecision:
    registry = build_model_registry(
        gemini_model=os.getenv("LLM_MODEL", GEMINI_DEFAULT_MODEL),
        gemini_configured=bool(os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")),
        groq_model=settings.GROQ_MODEL,
        groq_configured=bool(settings.GROQ_API_KEY),
    )
    return select_model(
        task, request, registry, provider_order=settings.LLM_TASK_PROVIDER_ORDER,
        provider=provider, min_input_tokens=min_input_tokens,
        performance_lookup=recent_performance if settings.LLM_PERFORMANCE_ROUTING_ENABLED else None,
        performance_min_samples=settings.LLM_PERFORMANCE_MIN_SAMPLES,
    )


def get_task_llm(
    task: TaskType, request: GenerationRequest, *, provider: ProviderName | None = None,
) -> RosettaLLM:
    decision = route_generation(task, request, provider=provider)
    llm = get_llm() if decision.provider == "gemini" else get_llm(decision.provider)
    if llm.handler.model != decision.model:
        raise RoutingError("The configured model changed after initialization")
    return llm


def generate_for_task(
    task: TaskType, prompt: Prompt, *, provider: ProviderName | None = None,
    response_format: ResponseFormat = "text", generation: GenerationOptions | None = None,
    context: EvaluationContext = EvaluationContext(), budget: GenerationBudget | None = None,
) -> GenerationResponse:
    request = build_request(prompt, response_format=response_format, generation=generation)
    return converge_for_task(task, request, provider=provider, context=context, budget=budget).response


def _execute_generation(
    provider: ProviderName, model: str, request: GenerationRequest, timeout: float,
) -> GenerationResponse:
    try:
        handler = get_generation_handler(provider)
        if handler.model != model:
            raise RoutingError("The configured model changed after initialization")
        return handler.generate(request, timeout=timeout)
    except GenerationError:
        raise
    except Exception:
        # SDK errors may contain request bodies or credentials. Unknown failures are terminal.
        raise GenerationError("Generation failed unexpectedly") from None


def converge_for_task(
    task: TaskType, request: GenerationRequest, *, provider: ProviderName | None = None,
    context: EvaluationContext = EvaluationContext(), parse: Callable[[str], T] | None = None,
    budget: GenerationBudget | None = None,
) -> ConvergenceResult[T]:
    return converge(
        task, request, route=route_generation, execute=_execute_generation, provider=provider,
        context=context, parse=parse, budget=budget, policy=_convergence_policy(),
        monitor=publish_executions if settings.LLM_EXECUTION_MONITORING_ENABLED else None,
    )


def _convergence_policy() -> ConvergencePolicy:
    return ConvergencePolicy(
        max_attempts=settings.LLM_MAX_GENERATION_ATTEMPTS,
        deadline_seconds=settings.LLM_EXECUTION_DEADLINE_SECONDS,
        judge_enabled=settings.LLM_JUDGE_ENABLED,
    )


def new_generation_budget() -> GenerationBudget:
    return GenerationBudget.start(_convergence_policy())


def generate_response(prompt: str, *, response_format: ResponseFormat = "text") -> str:
    llm = get_llm()
    if response_format == "text":
        return llm.invoke(prompt).text
    return llm.invoke(prompt, response_format=response_format).text
