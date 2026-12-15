import json
import os
import unittest
from unittest.mock import Mock, patch

import httpx
from google.genai.types import GenerateContentResponse
from pydantic import SecretStr

from app.core.config import Settings
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL
from app.rosetta.gemini import GeminiProvider
from app.rosetta.groq import GroqProvider
from app.rosetta.handler import GenerationHandler, ProviderError, UnsupportedGenerationRequest, to_ir
from app.rosetta.schemas import GenerationRequest
from app.services.llm_service import get_generation_handler, get_llm


MODEL = "openai/gpt-oss-20b"
FAKE_KEY = SecretStr("mock-groq-key")
ANSWER = '{"answer":"Four"}'
MESSAGES = [
    {"role": "system", "content": "You are a math tutor. Return JSON."},
    {"role": "user", "content": "What is two plus two?"},
    {"role": "assistant", "content": ANSWER},
    {"role": "user", "content": "Repeat that in JSON."},
]


def completion(model=MODEL, *, usage=True):
    body = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1720000000,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": ANSWER},
            "finish_reason": "stop",
        }],
    }
    if usage:
        body["usage"] = {
            "prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17,
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
    return body


class GroqTests(unittest.TestCase):
    def groq_provider(self, respond, *, model=MODEL):
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(respond)))
        return GroqProvider(model=model, api_key=FAKE_KEY, client=client)

    def test_common_request_translates_and_normalizes_in_both_providers(self):
        shared = GenerationRequest(
            messages=MESSAGES,
            response_format="json_object",
            generation={
                "temperature": 0.4, "top_p": 0.8, "max_tokens": 90, "seed": 12, "stop_sequences": ["END"],
            },
        )
        sdk = Mock()
        sdk.models.generate_content.return_value = GenerateContentResponse(
            model_version=MODEL,
            candidates=[{
                "content": {"role": "model", "parts": [{"text": ANSWER}]},
                "finish_reason": "STOP",
            }],
            usage_metadata={
                "prompt_token_count": 12, "candidates_token_count": 5, "total_token_count": 17,
                "thoughts_token_count": 2,
            },
        )
        gemini = GenerationHandler(model=MODEL, provider=GeminiProvider(sdk))
        captured = []

        def respond(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://api.groq.com/openai/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer mock-groq-key")
            captured.append(json.loads(request.content))
            return httpx.Response(200, json=completion())

        groq = GenerationHandler(model=MODEL, provider=self.groq_provider(respond))
        # The same application request and model produce the same IR for both mock adapters.
        gemini_result = gemini.generate(shared)
        groq_result = groq.generate(shared)
        self.assertEqual(gemini_result, groq_result)
        self.assertEqual(groq_result.text, ANSWER)
        self.assertEqual(groq_result.usage.reasoning_tokens, 2)

        self.assertEqual(captured, [{
            "model": MODEL, "messages": MESSAGES, "include_reasoning": False,
            "temperature": 0.4, "top_p": 0.8, "max_completion_tokens": 90, "seed": 12, "stop": "END",
            "response_format": {"type": "json_object"},
        }])
        native_gemini = sdk.models.generate_content.call_args.kwargs
        config = native_gemini["config"]
        self.assertEqual(config.system_instruction.parts[0].text, MESSAGES[0]["content"])
        self.assertEqual(native_gemini["contents"], [
            {"role": "user", "parts": [{"text": MESSAGES[1]["content"]}]},
            {"role": "model", "parts": [{"text": ANSWER}]},
            {"role": "user", "parts": [{"text": MESSAGES[3]["content"]}]},
        ])
        self.assertEqual(config.response_mime_type, "application/json")
        self.assertEqual(config.max_output_tokens, 90)
        self.assertEqual(config.temperature, 0.4)
        self.assertEqual(config.top_p, 0.8)
        self.assertEqual(config.seed, 12)
        self.assertEqual(config.stop_sequences, ["END"])

    def test_qwen_uses_its_reasoning_control_and_usage_can_be_absent(self):
        model = "qwen/qwen3.8-27b"

        def respond(request):
            body = json.loads(request.content)
            self.assertEqual(body["reasoning_format"], "hidden")
            self.assertNotIn("include_reasoning", body)
            self.assertNotIn("response_format", body)
            return httpx.Response(200, json=completion(model, usage=False))

        handler = GenerationHandler(model=model, provider=self.groq_provider(respond, model=model))
        result = handler.generate(GenerationRequest(messages=MESSAGES))
        self.assertEqual(result.text, ANSWER)
        self.assertIsNone(result.usage)

    def test_capability_errors_prevent_network_calls(self):
        respond = Mock()
        provider = self.groq_provider(respond)
        base = to_ir(GenerationRequest(messages=MESSAGES), model=MODEL)
        for changes, message in (
            ({"generation": {"top_k": 10}}, "top_k"),
            ({"generation": {"stop_sequences": ["1", "2", "3", "4", "5"]}}, "four stop"),
            ({"response_format": {"type": "json_schema", "json_schema": {}}}, "JSON object"),
            ({"stream": {"enabled": True}}, "only text"),
            ({"service_tier": "auto"}, "only text"),
            ({"model": "other-model"}, "configured model"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(UnsupportedGenerationRequest, message):
                provider.generate({**base, **changes})
        respond.assert_not_called()

    def test_unconfigured_or_unlisted_groq_is_rejected_before_client_creation(self):
        with patch("app.rosetta.groq.httpx.Client") as client:
            for model, key, message in (
                (MODEL, None, "credentials are missing"),
                (MODEL, SecretStr(""), "credentials are missing"),
                (None, FAKE_KEY, "configured explicitly"),
                ("llama-3.1-8b-instant", FAKE_KEY, "Free Plan"),
            ):
                with self.subTest(message=message), self.assertRaisesRegex(ProviderError, message):
                    GroqProvider(model=model, api_key=key)
            client.assert_not_called()

    def test_settings_load_and_mask_optional_groq_credentials(self):
        with patch.dict(os.environ, clear=True):
            self.assertIsNone(Settings(_env_file=None).GROQ_API_KEY)
        with patch.dict(os.environ, {"GROQ_API_KEY": "mock-groq-key", "GROQ_MODEL": MODEL}, clear=True):
            config = Settings(_env_file=None)
            self.assertEqual(config.GROQ_API_KEY, FAKE_KEY)
            self.assertEqual(config.GROQ_MODEL, MODEL)
            self.assertNotIn("mock-groq-key", repr(config))

    def test_groq_is_explicit_and_gemini_remains_default(self):
        get_llm.cache_clear()
        self.addCleanup(get_llm.cache_clear)
        with (
            patch.dict(os.environ, {"LLM_MODEL": GEMINI_DEFAULT_MODEL}),
            patch("app.services.llm_service.settings", Mock(GROQ_MODEL=MODEL, GROQ_API_KEY=None)) as config,
            patch("app.services.llm_service.GeminiProvider.from_environment") as gemini,
            patch("app.rosetta.groq.httpx.Client"),
        ):
            with self.assertRaisesRegex(ProviderError, "credentials are missing"):
                get_generation_handler("groq")
            gemini.assert_not_called()
            self.assertIs(get_llm().handler.provider, gemini.return_value)
            config.GROQ_API_KEY = FAKE_KEY
            handler = get_generation_handler("groq")
            self.assertIsInstance(handler.provider, GroqProvider)
            self.assertEqual(handler.model, MODEL)
            self.assertIs(get_llm().handler.provider, gemini.return_value)
            self.assertIs(get_generation_handler().provider, gemini.return_value)
            gemini.assert_called_once_with()

    def test_provider_status_codes_are_sanitized_and_not_retried(self):
        sensitive = "private-prompt mock-groq-key"
        for status, message in (
            (401, "authentication"), (403, "authorization"), (429, "rate limit"),
            (408, "timed out"), (504, "timed out"), (500, "failed"), (400, "rejected"),
        ):
            respond = Mock(return_value=httpx.Response(status, json={"error": {"message": sensitive}}))
            handler = GenerationHandler(model=MODEL, provider=self.groq_provider(respond))
            with self.subTest(status=status), self.assertRaisesRegex(ProviderError, message) as raised:
                handler.generate(GenerationRequest(messages=MESSAGES))
            self.assertEqual(raised.exception.status_code, status)
            self.assertNotIn(sensitive, str(raised.exception))
            respond.assert_called_once()

    def test_connection_timeout_and_malformed_completion(self):
        for respond, message in (
            (Mock(side_effect=httpx.ReadTimeout("private-body")), "timed out"),
            (Mock(side_effect=httpx.ConnectError("private-body")), "connection failed"),
            (Mock(return_value=httpx.Response(200, text="private-body")), "invalid response"),
            (Mock(return_value=httpx.Response(200, json={"choices": [None]})), "invalid response"),
        ):
            handler = GenerationHandler(model=MODEL, provider=self.groq_provider(respond))
            with self.subTest(message=message), self.assertRaisesRegex(ProviderError, message) as raised:
                handler.generate(GenerationRequest(messages=MESSAGES))
            self.assertNotIn("private-body", str(raised.exception))
