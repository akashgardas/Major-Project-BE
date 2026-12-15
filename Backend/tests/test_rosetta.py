import json
import os
import unittest
from unittest.mock import Mock, patch

import httpx
import httpx2
from google import genai
from google.genai import errors, types
from llm_rosetta.converters.llm.google_generate import GoogleGenerateConverter
from pydantic import ValidationError

from app.orchestration.convergence import ConvergenceSafetyError
from app.orchestration.router import RoutingDecision
from app.rosetta.gemini import GeminiProvider
from app.rosetta.handler import GenerationError, GenerationHandler, ProviderError, to_ir
from app.rosetta.schemas import GenerationRequest
from app.services.question_generation import QuestionGenerationError, generate_questions
from app.services.query_rewriter import rewrite_query


MODEL = "gemini-test"
USER = {"role": "user", "content": "Explain an equation."}


def gemini_text(text, *, finish_reason="STOP"):
    return types.GenerateContentResponse(
        model_version=MODEL,
        candidates=[{
            "content": {"role": "model", "parts": [
                {"text": "Private reasoning", "thought": True, "thought_signature": b"\xff\x00"},
                {"text": text},
            ]},
            "finish_reason": finish_reason,
        }],
        usage_metadata={
            "prompt_token_count": 8,
            "candidates_token_count": 4,
            "thoughts_token_count": 3,
            "total_token_count": 15,
        },
    )


class RosettaTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.handler = GenerationHandler(model=MODEL, provider=GeminiProvider(self.client))
        self.generate_content = self.client.models.generate_content
        self.request = GenerationRequest(messages=[USER])

    def test_request_validation_rejects_unsupported_inputs(self):
        for payload in (
            {"messages": []},
            {"messages": [{"role": "user", "content": "  "}]},
            {"messages": [{"role": "tool", "content": "result"}]},
            {"messages": [{"role": "system", "content": "System only"}]},
            {"messages": [{"role": "assistant", "content": "Answer first"}, USER]},
            {"messages": [USER, {"role": "system", "content": "Late instruction"}]},
            {"messages": [USER], "stream": True},
            {"messages": [USER], "generation": {"logit_bias": {}}},
            {"messages": [USER], "generation": {"temperature": 3}},
            {"messages": [USER], "generation": {"max_tokens": "30"}},
            {"messages": [USER], "response_format": "json_schema"},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                GenerationRequest.model_validate(payload)
        self.generate_content.assert_not_called()

    def test_environment_reuses_gemini_credentials_and_timeout(self):
        with (
            patch.dict(os.environ, {"GOOGLE_API_KEY": "primary-test", "GEMINI_API_KEY": "fallback-test"}),
            patch("app.rosetta.gemini.genai.Client") as client,
        ):
            GeminiProvider.from_environment()
            options = client.call_args.kwargs
            self.assertEqual(options["api_key"], "primary-test")
            self.assertFalse(options["vertexai"])
            self.assertEqual(options["http_options"].timeout, 30_000)
            self.assertEqual(options["http_options"].retry_options.attempts, 1)

            with patch.dict(os.environ, {"GOOGLE_API_KEY": ""}):
                GeminiProvider.from_environment()
            self.assertEqual(client.call_args.kwargs["api_key"], "fallback-test")

    def test_ir_and_gemini_preserve_system_history_and_generation(self):
        request = GenerationRequest(
            messages=[
                {"role": "system", "content": "Use the supplied material.\n"},
                {"role": "system", "content": "Cite the source."},
                USER,
                {"role": "assistant", "content": "An equation gives an equality."},
                {"role": "user", "content": "Apply that to x + 2 = 3."},
            ],
            generation={
                "temperature": 0.0, "top_p": 0.8, "top_k": 20, "max_tokens": 120,
                "seed": 0, "stop_sequences": ["END"],
            },
            response_format="json_object",
        )
        ir = to_ir(request, model=MODEL)
        self.assertEqual(ir["messages"][0]["content"], [{"type": "text", "text": "Use the supplied material.\n"}])
        self.assertEqual(ir["generation"]["max_tokens"], 120)
        self.assertEqual(ir["response_format"], {"type": "json_object"})

        raw_json = '{"answer": "x is 1"}'
        self.generate_content.return_value = gemini_text(raw_json)
        self.assertEqual(self.handler.generate(request).text, raw_json)
        sdk_request = self.generate_content.call_args.kwargs
        self.assertEqual(sdk_request["model"], MODEL)
        self.assertEqual(sdk_request["contents"], [
            {"role": "user", "parts": [{"text": USER["content"]}]},
            {"role": "model", "parts": [{"text": "An equation gives an equality."}]},
            {"role": "user", "parts": [{"text": "Apply that to x + 2 = 3."}]},
        ])
        config = sdk_request["config"]
        self.assertEqual(
            [part.text for part in config.system_instruction.parts],
            ["Use the supplied material.\n", "Cite the source."],
        )
        self.assertEqual(config.model_dump(exclude={"system_instruction"}, exclude_none=True), {
            "temperature": 0.0, "top_p": 0.8, "top_k": 20, "max_output_tokens": 120,
            "seed": 0, "stop_sequences": ["END"], "response_mime_type": "application/json",
            "automatic_continuation": False,
        })

    def test_sdk_serializes_the_translated_request(self):
        def respond(request):
            self.assertTrue(request.url.path.endswith(f"/models/{MODEL}:generateContent"))
            body = json.loads(request.content)
            self.assertEqual(body["systemInstruction"]["parts"], [{"text": "Return JSON."}])
            self.assertEqual(body["contents"], [{"role": "user", "parts": [{"text": USER["content"]}]}])
            config = body["generationConfig"]
            self.assertEqual(config["responseMimeType"], "application/json")
            self.assertEqual(config["maxOutputTokens"], 40)
            return httpx2.Response(200, json={
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": "{}"}]},
                    "finishReason": "STOP",
                }],
            })

        with httpx2.Client(transport=httpx2.MockTransport(respond)) as transport:
            with genai.Client(
                api_key="test-key",
                vertexai=False,
                http_options=types.HttpOptions(httpx_client=transport),
            ) as sdk:
                handler = GenerationHandler(model=MODEL, provider=GeminiProvider(sdk))
                result = handler.generate(GenerationRequest(
                    messages=[{"role": "system", "content": "Return JSON."}, USER],
                    response_format="json_object",
                    generation={"max_tokens": 40},
                ))
        self.assertEqual(result.text, "{}")

    def test_response_ir_and_normalized_text_exclude_thoughts(self):
        self.generate_content.return_value = gemini_text("Visible answer", finish_reason="MAX_TOKENS")
        response = self.handler.generate(self.request)
        self.assertEqual(response.text, "Visible answer")
        self.assertEqual(response.finish_reason, "length")
        self.assertEqual(response.model, MODEL)
        self.assertEqual(response.usage.model_dump(), {
            "prompt_tokens": 8, "completion_tokens": 4, "reasoning_tokens": 3, "total_tokens": 15,
        })
        self.assertIsNone(self.generate_content.call_args.kwargs["config"].response_mime_type)

    def test_translation_warnings_prevent_execution(self):
        with patch.object(GoogleGenerateConverter, "request_to_provider", return_value=({}, ["Lost field"])):
            with self.assertRaisesRegex(GenerationError, "cannot preserve"):
                self.handler.generate(self.request)
        self.generate_content.assert_not_called()

    def test_blocked_and_empty_responses(self):
        for native, message in (
            (types.GenerateContentResponse(prompt_feedback={"block_reason": "SAFETY"}), "blocked"),
            (types.GenerateContentResponse(), "no response"),
            (gemini_text(" "), "no text"),
            (gemini_text("Partial", finish_reason="CONTINUATION"), "unfinished"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(GenerationError, message):
                self.generate_content.return_value = native
                self.handler.generate(self.request)

    def test_provider_errors_are_sanitized(self):
        for error, status, message in (
            (errors.ClientError(429, {"error": {"message": "Private details"}}), 429, "rate limit"),
            (errors.ClientError(403, {"error": {"message": "Private details"}}), 403, "failed"),
            (httpx.ReadTimeout("Private details"), None, "timed out"),
            (httpx.ConnectError("Private details"), None, "connection failed"),
        ):
            with self.subTest(status=status, message=message):
                self.generate_content.side_effect = error
                with self.assertRaisesRegex(ProviderError, message) as raised:
                    self.handler.generate(self.request)
                self.assertEqual(raised.exception.status_code, status)
                self.assertNotIn("Private details", str(raised.exception))

    def test_quiz_validation_and_rate_limit_behavior(self):
        quiz = json.dumps({"questions": [{
            "question_text": "What is 2 + 2?", "options": ["4", "2", "3", "5"], "correct_option": 0,
            "explanation": "Two plus two equals four.", "subtopic": "Addition", "difficulty": "easy",
        }]})
        self.generate_content.side_effect = [
            gemini_text("{}"),
            gemini_text(quiz),
            errors.ClientError(429, {"error": {"message": "Rate limited"}}),
        ]
        with (
            patch("app.services.llm_service.route_generation", return_value=RoutingDecision("gemini", MODEL, "Test", ())),
            patch("app.services.llm_service.get_generation_handler", return_value=self.handler),
            patch("app.services.llm_service.settings.LLM_JUDGE_ENABLED", False),
            patch("app.services.llm_service.settings.LLM_MAX_GENERATION_ATTEMPTS", 3),
        ):
            questions = generate_questions("Arithmetic", "easy", 1)
            self.assertEqual(questions[0].correct_option, 0)
            with self.assertRaises(QuestionGenerationError):
                generate_questions("Arithmetic", "easy", 1)
        self.assertEqual(self.generate_content.call_count, 3)
        self.assertIn(
            "Regenerate the complete set",
            self.generate_content.call_args_list[1].kwargs["config"].system_instruction.parts[0].text,
        )

    def test_query_rewriter_falls_back_after_provider_error(self):
        self.generate_content.side_effect = httpx.ReadTimeout("Private details")
        with (
            patch("app.services.llm_service.route_generation", return_value=RoutingDecision("gemini", MODEL, "Test", ())),
            patch("app.services.llm_service.get_generation_handler", return_value=self.handler),
        ):
            self.assertEqual(rewrite_query("Can you explain it?"), "Can you explain it?")

    def test_query_rewriter_propagates_provider_safety_block(self):
        self.generate_content.return_value = types.GenerateContentResponse(prompt_feedback={"block_reason": "OTHER"})
        with (
            patch("app.services.llm_service.route_generation", return_value=RoutingDecision("gemini", MODEL, "Test", ())),
            patch("app.services.llm_service.get_generation_handler", return_value=self.handler),
            self.assertRaises(ConvergenceSafetyError),
        ):
            rewrite_query("Can you explain the previous topic?")
        self.generate_content.assert_called_once()
