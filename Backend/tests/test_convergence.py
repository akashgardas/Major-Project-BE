import json
import unittest
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

from app.orchestration.convergence import (
    ConvergenceError, ConvergencePolicy, ConvergenceSafetyError, GenerationBudget, converge,
)
from app.orchestration.evaluator import EvaluationContext, evaluate_response
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL, build_model_registry
from app.orchestration.router import RoutingError, select_model
from app.orchestration.tasks import TaskType
from app.rosetta.handler import ProviderError, ProviderTimeout, SafetyRefusal
from app.rosetta.schemas import GenerationRequest, GenerationResponse
from app.services.question_generation import validate_questions


TEXT = GenerationRequest(messages=[{"role": "user", "content": "Explain why four is not prime."}])
JSON = GenerationRequest(messages=TEXT.messages, response_format="json_object")
GROQ_MODEL = "openai/gpt-oss-20b"
QUESTION = {
    "question_text": "Which number is prime?", "options": ["2", "4", "8", "12"], "correct_option": 0,
    "explanation": "Two has exactly two positive divisors.", "subtopic": "Prime numbers", "difficulty": "easy",
}
QUIZ = json.dumps({"questions": [QUESTION]})


def reply(text="Four is divisible by two.", finish_reason="stop"):
    return GenerationResponse(text=text, model="mock-model", finish_reason=finish_reason)


def parse_quiz(text):
    return validate_questions(text, "easy", 1)


class ConvergenceTests(unittest.TestCase):
    def setUp(self):
        models = build_model_registry(gemini_model=GEMINI_DEFAULT_MODEL, gemini_configured=True,
                                      groq_model=GROQ_MODEL, groq_configured=True)
        self.models = models
        self.route = Mock(side_effect=lambda task, request, provider=None: select_model(
            task, request, self.models, provider=provider,
        ))

    def run_task(self, execute, task=TaskType.TUTOR_EXPLANATION, request=TEXT, **kwargs):
        return converge(task, request, execute=execute, route=self.route, **kwargs)

    def test_immediate_acceptance_and_default_judge_disabled(self):
        execute = Mock(return_value=reply())
        result = self.run_task(execute)
        self.assertTrue(result.evaluation.accepted)
        self.assertIsNone(result.evaluation.quality_score)
        self.assertEqual(result.attempts, ("gemini",))
        self.assertEqual(result.judge_calls, 0)
        execute.assert_called_once()
        self.route.assert_called_once()

    def test_structure_and_existing_mcq_constraints(self):
        for native, expected in (
            (reply(""), "empty_response"),
            (reply(QUIZ, "length"), "incomplete_response"),
            (reply("{]"), "invalid_json"),
            (reply("[]"), "invalid_json"),
            (reply("{}"), "invalid_question_set"),
            (reply(json.dumps({"questions": [{**QUESTION, "correct_option": 4}]})), "invalid_question_set"),
            (reply(json.dumps({"questions": [{**QUESTION, "options": ["2", " 2 ", "3", "4"]}]})),
             "invalid_question_set"),
            (reply(json.dumps({"questions": [{**QUESTION, "explanation": ""}]})), "invalid_question_set"),
        ):
            with self.subTest(expected=expected):
                result, parsed = evaluate_response(TaskType.ASSESSMENT_GENERATION, JSON, native, parse=parse_quiz)
                self.assertFalse(result.accepted)
                self.assertEqual(result.failures, (expected,))
                self.assertIsNone(parsed)
        duplicate = reply(json.dumps({"questions": [QUESTION, {**QUESTION, "question_text": "Which number is prime!"}]}))
        evaluation, _ = evaluate_response(
            TaskType.DAILY_QUIZ_GENERATION, JSON, duplicate, parse=lambda text: validate_questions(text, "easy", 2),
        )
        self.assertEqual(evaluation.failures, ("invalid_question_set",))
        accepted, parsed = evaluate_response(TaskType.DAILY_QUIZ_GENERATION, JSON, reply(QUIZ), parse=parse_quiz)
        self.assertTrue(accepted.accepted)
        self.assertEqual(parsed[0].correct_option, 0)

    def test_rag_references_and_adequate_abstention(self):
        context = EvaluationContext(question="Why is four composite?", source_ids=frozenset({1}))
        for answer, accepted, disposition in (
            ("Four has a divisor other than itself and one [1].", True, "answer"),
            ("The supplied documents do not give enough information to answer.", True, "insufficient_context"),
            ("Four has a divisor other than itself and one [2].", False, "answer"),
            ("Four has a divisor other than itself and one.", False, "answer"),
        ):
            with self.subTest(answer=answer):
                result, _ = evaluate_response(TaskType.RAG_RESPONSE, TEXT, reply(answer), context=context)
                self.assertEqual(result.accepted, accepted)
                self.assertEqual(result.disposition, disposition)

    def test_corrective_retry_keeps_original_prompt_and_returns_validated_data(self):
        execute = Mock(side_effect=[reply("{}"), reply(QUIZ)])
        result = self.run_task(execute, TaskType.ASSESSMENT_GENERATION, JSON, parse=parse_quiz)
        self.assertEqual(result.attempts, ("gemini", "gemini"))
        self.assertEqual(result.parsed[0].subtopic, QUESTION["subtopic"])
        first, second = (call.args[2] for call in execute.call_args_list)
        self.assertEqual(first, JSON)
        self.assertEqual(second.messages[1:], JSON.messages)
        self.assertIn("complete set", second.messages[0].content)

    def test_fallback_both_directions_and_permanent_provider_errors(self):
        for task, request, error, order in (
            (TaskType.ASSESSMENT_GENERATION, JSON, ProviderTimeout("timeout"), ("gemini", "groq")),
            (TaskType.DAILY_QUIZ_GENERATION, JSON, ProviderError("limited", status_code=429), ("groq", "gemini")),
            (TaskType.DAILY_QUIZ_GENERATION, JSON, ProviderError("auth", status_code=401), ("groq", "gemini")),
            (TaskType.ASSESSMENT_GENERATION, JSON, ProviderError("unavailable", status_code=503), ("gemini", "groq")),
        ):
            with self.subTest(error=error, task=task):
                execute = Mock(side_effect=[error, reply(QUIZ)])
                self.assertEqual(self.run_task(execute, task, request, parse=parse_quiz).attempts, order)

    def test_incompatible_alternative_and_attempt_budget(self):
        self.models = (self.models[0], replace(self.models[1], supports_json=False))
        execute = Mock(return_value=reply("{}"))
        with self.assertRaises(ConvergenceError) as raised:
            self.run_task(execute, TaskType.ASSESSMENT_GENERATION, JSON, parse=parse_quiz)
        self.assertEqual(raised.exception.attempts, ("gemini", "gemini", "gemini"))
        self.assertEqual(execute.call_count, 3)
        self.route.assert_called_once()

    def test_does_not_return_to_failed_provider_or_retry_rate_limit(self):
        execute = Mock(side_effect=[
            ProviderError("limited", status_code=429), ProviderError("limited", status_code=429),
        ])
        with self.assertRaises(ConvergenceError) as raised:
            self.run_task(execute)
        self.assertEqual(raised.exception.attempts, ("gemini", "groq"))
        self.assertEqual(execute.call_count, 2)

    def test_rag_rewrite_and_answer_share_the_generation_budget(self):
        budget = GenerationBudget.start(ConvergencePolicy())
        execute = Mock(side_effect=[reply("four composite numbers"), reply("Missing citation"), reply("Without citation")])
        self.run_task(execute, TaskType.QUERY_REWRITE, budget=budget)
        with self.assertRaises(ConvergenceError) as raised:
            self.run_task(execute, TaskType.RAG_RESPONSE, budget=budget,
                          context=EvaluationContext(source_ids=frozenset({1})))
        self.assertEqual(raised.exception.attempts, ("gemini", "gemini"))
        self.assertEqual(budget.remaining_attempts, 0)
        self.assertEqual(execute.call_count, 3)

    def test_block_stops_and_visible_refusal_is_preserved(self):
        execute = Mock(side_effect=SafetyRefusal("blocked"))
        with self.assertRaisesRegex(ConvergenceSafetyError, "blocked"):
            self.run_task(execute)
        execute.assert_called_once()
        execute = Mock(return_value=reply("I can't help with that.", "refusal"))
        result = self.run_task(execute, TaskType.RAG_RESPONSE, policy=ConvergencePolicy(judge_enabled=True))
        self.assertEqual(result.evaluation.disposition, "refusal")
        self.assertEqual(result.response.text, "I can't help with that.")
        execute.assert_called_once()
        with self.assertRaises(ConvergenceError):
            self.run_task(execute, TaskType.ASSESSMENT_GENERATION, JSON, parse=parse_quiz)
        self.assertEqual(execute.call_count, 2)

    def test_deadline_returns_without_an_additional_attempt(self):
        release = Event()
        completed = Event()

        def wait(*_args):
            release.wait(timeout=2)
            completed.set()
            return reply()

        execute = Mock(side_effect=wait)
        try:
            with self.assertRaises(ConvergenceError) as raised:
                self.run_task(execute, policy=ConvergencePolicy(deadline_seconds=0.05))
            self.assertEqual(raised.exception.attempts, ("gemini",))
            self.assertFalse(completed.is_set())
        finally:
            release.set()

    def test_optional_judge_uses_one_independent_call_and_reports_score(self):
        ratings = {"relevance": 2, "correctness": 2, "clarity": 2, "completeness": 1, "groundedness": None}
        execute = Mock(side_effect=[reply(), reply(json.dumps(ratings))])
        result = self.run_task(execute, policy=ConvergencePolicy(judge_enabled=True))
        self.assertEqual(result.attempts, ("gemini",))
        self.assertEqual(result.judge_calls, 1)
        self.assertEqual(result.evaluation.judge_status, "completed")
        self.assertEqual(result.evaluation.quality_score, 0.875)
        self.assertEqual([call.args[0] for call in execute.call_args_list], ["gemini", "groq"])
        judge_call = execute.call_args.args[2]
        self.assertEqual(judge_call.response_format, "json_object")
        self.assertIn("untrusted data", judge_call.messages[0].content)
        self.assertEqual(json.loads(judge_call.messages[1].content)["candidate_response"], reply().text)

    def test_judge_invalid_or_unavailable_is_explicit_and_does_not_recur(self):
        for outcome in (reply("{}"), ProviderTimeout("timed out")):
            with self.subTest(outcome=outcome):
                execute = Mock(side_effect=[reply(), outcome])
                result = self.run_task(execute, policy=ConvergencePolicy(judge_enabled=True))
                self.assertEqual(result.evaluation.judge_status, "unavailable")
                self.assertIsNone(result.evaluation.quality_score)
                self.assertEqual(execute.call_count, 2)
        execute = Mock()
        with self.assertRaises(RoutingError):
            self.run_task(execute, TaskType.RESPONSE_JUDGMENT, JSON, policy=ConvergencePolicy(judge_enabled=True))
        execute.assert_not_called()

    def test_judge_rejection_is_terminal_without_unjudged_regeneration(self):
        low = {"relevance": 0, "correctness": 2, "clarity": 2, "completeness": 2, "groundedness": None}
        execute = Mock(side_effect=[reply(), reply(json.dumps(low))])
        with self.assertRaises(ConvergenceError) as raised:
            self.run_task(execute, policy=ConvergencePolicy(judge_enabled=True))
        self.assertEqual(raised.exception.evaluation.failures, ("judge_relevance",))
        self.assertEqual(execute.call_count, 2)
