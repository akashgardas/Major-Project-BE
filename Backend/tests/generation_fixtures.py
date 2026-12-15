from contextlib import contextmanager
from unittest.mock import patch

from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL
from app.orchestration.router import RoutingDecision
from app.rosetta.schemas import GenerationResponse


@contextmanager
def mock_text_generation(invoke):
    """Exercise convergence while replacing provider selection and execution in service tests."""
    def execute(_provider, model, request, _timeout):
        prompt = request.messages[-1].content if request.response_format == "json_object" else request.messages
        result = invoke(prompt, response_format=request.response_format)
        return GenerationResponse(text=result.text, model=model, finish_reason="stop")

    decision = RoutingDecision("gemini", GEMINI_DEFAULT_MODEL, "Test model", ())
    with (
        patch("app.services.llm_service.route_generation", return_value=decision),
        patch("app.services.llm_service._execute_generation", side_effect=execute),
        patch("app.services.llm_service.settings.LLM_JUDGE_ENABLED", False),
        patch("app.services.llm_service.settings.LLM_MAX_GENERATION_ATTEMPTS", 3),
    ):
        yield
