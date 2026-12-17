from contextlib import contextmanager
from unittest.mock import patch

from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL
from app.orchestration.router import RoutingDecision
from app.rosetta.schemas import GenerationResponse


def lesson_fixture():
    return {
        "explanation": ["Variables store values.", "<script id=\"lesson-fixture-script\">window.lessonExecuted=true</script>"],
        "learning_objectives": ["Choose a type for a report value."],
        "practical_examples": [{"title": "Sales report", "explanation": "Use an integer for units sold."}],
        "code_examples": [{"title": "Count sales", "explanation": "Assign the total.", "language": "Python", "code": "units = 3"}],
        "important_concepts": ["Types express intended operations."],
        "common_mistakes": ["Convert numeric input before adding it."],
        "summary": "Choose types that match the data.",
        "revision_points": ["Compare numbers and text."],
    }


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
