import os
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from pydantic import SecretStr, ValidationError

from app.core.config import Settings, settings
from app.orchestration.convergence import ConvergenceError
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL, build_model_registry
from app.orchestration.router import RoutingError, select_model
from app.orchestration.tasks import Capability, TaskType
from app.rosetta.handler import ProviderError
from app.rosetta.schemas import GenerationRequest
from app.services.llm_service import generate_for_task


GROQ_MODEL = "openai/gpt-oss-20b"
TEXT = GenerationRequest(messages=[{"role": "user", "content": "Explain a prime number."}])
JSON = GenerationRequest(
    messages=[{"role": "user", "content": "Return a JSON object about prime numbers."}],
    response_format="json_object",
)


def registry(**overrides):
    config = {
        "gemini_model": GEMINI_DEFAULT_MODEL,
        "gemini_configured": True,
        "groq_model": GROQ_MODEL,
        "groq_configured": True,
    }
    return build_model_registry(**(config | overrides))


class ModelRouterTests(unittest.TestCase):
    def test_registry_excludes_missing_and_unsupported_configurations(self):
        self.assertEqual([(m.provider, m.model) for m in registry()], [
            ("gemini", GEMINI_DEFAULT_MODEL), ("groq", GROQ_MODEL),
        ])
        for overrides in (
            {"groq_configured": False},
            {"groq_model": None},
            {"groq_model": "unverified-groq-model"},
            {"groq_model": GEMINI_DEFAULT_MODEL},
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual([model.provider for model in registry(**overrides)], ["gemini"])
        self.assertEqual([m.provider for m in registry(gemini_model="unverified-gemini")], ["groq"])
        self.assertEqual(registry(gemini_configured=False, groq_configured=False), ())

    def test_task_defaults_and_ordered_alternatives(self):
        for task, request, expected in (
            (TaskType.TUTOR_EXPLANATION, TEXT, "gemini"),
            (TaskType.RAG_RESPONSE, TEXT, "gemini"),
            (TaskType.QUERY_REWRITE, TEXT, "groq"),
            (TaskType.ASSESSMENT_GENERATION, JSON, "gemini"),
            (TaskType.DAILY_QUIZ_GENERATION, JSON, "groq"),
        ):
            with self.subTest(task=task):
                decision = select_model(task, request, registry())
                self.assertEqual(decision.provider, expected)
                self.assertEqual(decision.model, {"gemini": GEMINI_DEFAULT_MODEL, "groq": GROQ_MODEL}[expected])
                self.assertIn("Preferred provider", decision.reason)
                self.assertEqual(len(decision.alternatives), 1)
                self.assertNotEqual(decision.alternatives[0].provider, expected)

    def test_preferences_are_configurable_and_explicit_selection_stays_pinned(self):
        with patch.dict(os.environ, {
            "LLM_TASK_PROVIDER_ORDER": '{"assessment_generation":["groq","gemini"]}',
        }, clear=True):
            orders = Settings(_env_file=None).LLM_TASK_PROVIDER_ORDER
        selected = select_model(TaskType.ASSESSMENT_GENERATION, JSON, registry(), provider_order=orders)
        self.assertEqual(selected.provider, "groq")
        explicit = select_model(TaskType.ASSESSMENT_GENERATION, JSON, registry(), provider="gemini")
        self.assertEqual(explicit.provider, "gemini")
        self.assertEqual(explicit.alternatives, ())
        with self.assertRaises(RoutingError):
            select_model(TaskType.QUERY_REWRITE, TEXT, registry(groq_configured=False), provider="groq")
        with patch.dict(os.environ, {
            "LLM_TASK_PROVIDER_ORDER": '{"query_rewrite":["groq","groq"]}',
        }, clear=True), self.assertRaises(ValidationError):
            Settings(_env_file=None)

    def test_filters_free_tier_availability_and_structured_output(self):
        gemini, groq = registry()
        for incompatible in (
            replace(groq, configured=False), replace(groq, free_tier_eligible=False),
            replace(groq, supports_json=False), replace(groq, capabilities=frozenset()),
        ):
            with self.subTest(incompatible=incompatible):
                decision = select_model(TaskType.DAILY_QUIZ_GENERATION, JSON, [incompatible, gemini])
                self.assertEqual(decision.provider, "gemini")
                self.assertEqual(decision.alternatives, ())
        with self.assertRaisesRegex(RoutingError, "requires JSON"):
            select_model(TaskType.ASSESSMENT_GENERATION, TEXT, registry())

    def test_context_and_generation_parameters_filter_candidates(self):
        request = GenerationRequest(messages=TEXT.messages, generation={"max_tokens": 512})
        fit = select_model(TaskType.QUERY_REWRITE, request, registry(), min_input_tokens=130_560)
        self.assertEqual(fit.provider, "groq")
        large = select_model(TaskType.QUERY_REWRITE, request, registry(), min_input_tokens=130_561)
        self.assertEqual(large.provider, "gemini")
        self.assertEqual(large.alternatives, ())
        with self.assertRaisesRegex(RoutingError, "No configured free-tier model"):
            select_model(TaskType.QUERY_REWRITE, request, registry(), min_input_tokens=1_048_577)
        stops = GenerationRequest(messages=TEXT.messages, generation={"stop_sequences": list("ABCDE")})
        self.assertEqual(select_model(TaskType.QUERY_REWRITE, stops, registry()).provider, "gemini")
        top_k = GenerationRequest(messages=TEXT.messages, generation={"top_k": 5})
        with self.assertRaises(RoutingError):
            select_model(TaskType.QUERY_REWRITE, top_k, registry())

    def test_request_history_and_unicode_contribute_to_context(self):
        gemini, groq = registry()
        request = GenerationRequest(messages=[
            {"role": "system", "content": "instruction"},
            {"role": "user", "content": "数学" * 20},
        ], generation={"max_tokens": 10})
        constrained = replace(groq, context_window=100, capabilities=frozenset({Capability.TEXT, Capability.CONVERSATION}))
        self.assertEqual(select_model(TaskType.QUERY_REWRITE, request, [gemini, constrained]).provider, "gemini")

    def test_explicit_provider_failure_does_not_execute_an_alternative(self):
        groq = Mock()
        groq.handler.model = GROQ_MODEL
        groq.handler.generate.side_effect = ProviderError("Groq rate limit reached", status_code=429)
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "test-key", "LLM_MODEL": GEMINI_DEFAULT_MODEL}, clear=True),
            patch.object(settings, "GROQ_API_KEY", SecretStr("mock-groq-key")),
            patch.object(settings, "GROQ_MODEL", GROQ_MODEL),
            patch.object(settings, "LLM_TASK_PROVIDER_ORDER", {}),
            patch("app.services.llm_service.get_llm", return_value=groq) as get_llm,
        ):
            with self.assertRaises(ConvergenceError):
                generate_for_task(TaskType.QUERY_REWRITE, "What is an equation?", provider="groq")
        get_llm.assert_called_once_with("groq")
        groq.handler.generate.assert_called_once()
