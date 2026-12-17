import httpx
from llm_rosetta.converters.base.errors import ConversionError
from llm_rosetta.converters.llm.chat_completions import ChatCompletionsConverter
from llm_rosetta.ir.model import is_message, is_text_part
from llm_rosetta.ir.model.request import IRRequest
from llm_rosetta.ir.model.validation import ValidationError as IRValidationError
from pydantic import SecretStr

from app.rosetta.handler import (
    InvalidGenerationResponse, ProviderError, ProviderResult, ProviderTimeout, SafetyRefusal, UnsupportedGenerationRequest,
)
from app.rosetta.schemas import TokenUsage


_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
# These text models are listed in Groq's Free Plan limits and support JSON object mode.
_GPT_OSS_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}
_QWEN_MODEL = "qwen/qwen3.8-27b"
_FREE_MODELS = _GPT_OSS_MODELS | {_QWEN_MODEL}
_REQUEST_FIELDS = {"model", "messages", "generation", "response_format"}
_GENERATION_FIELDS = {"temperature", "top_p", "max_tokens", "stop_sequences", "seed"}


def _reported_usage(payload: dict) -> TokenUsage | None:
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    details = usage.get("completion_tokens_details")
    return TokenUsage.from_reported(
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        total_tokens=usage.get("total_tokens"),
        reasoning_tokens=details.get("reasoning_tokens") if isinstance(details, dict) else None,
    )


class GroqProvider:
    def __init__(
        self, *, model: str | None, api_key: SecretStr | None, client: httpx.Client | None = None,
    ):
        if not api_key:
            raise ProviderError("Groq API credentials are missing")
        if not model:
            raise ProviderError("GROQ_MODEL must be configured explicitly")
        if model not in _FREE_MODELS:
            raise ProviderError("GROQ_MODEL must be a supported Groq Free Plan text model")
        self.model = model
        self._api_key = api_key
        self._client = client if client is not None else httpx.Client(timeout=30.0)
        self._converter = ChatCompletionsConverter()

    def generate(self, request: IRRequest, *, timeout: float | None = None) -> ProviderResult:
        native = self._translate_request(request)
        options = {"timeout": min(timeout, 30)} if timeout is not None else {}
        try:
            response = self._client.post(
                _CHAT_COMPLETIONS_URL,
                headers={"Authorization": f"Bearer {self._api_key.get_secret_value()}"},
                json=native,
                follow_redirects=False,
                **options,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in {400, 403, 422}:
                try:
                    body = error.response.json()
                    detail = body.get("error", {})
                except (ValueError, AttributeError):
                    detail = {}
                if isinstance(detail, dict):
                    if any(
                        detail.get(field) in ("content_filter", "content_policy_violation", "safety_violation")
                        for field in ("code", "type")
                    ):
                        raise SafetyRefusal("Groq blocked the response") from None
                    if detail.get("code") == "json_validate_failed":
                        raise InvalidGenerationResponse("Groq returned invalid JSON") from None
            if status in {401, 403}:
                message = "Groq authentication or authorization failed"
            elif status == 429:
                message = "Groq rate limit reached"
            elif status in {408, 504}:
                raise ProviderTimeout("Groq request timed out", status_code=status) from None
            else:
                message = "Groq rejected or failed the request"
            raise ProviderError(message, status_code=status) from None
        except httpx.TimeoutException:
            raise ProviderTimeout("Groq request timed out") from None
        except httpx.RequestError:
            raise ProviderError("Groq connection failed") from None

        usage = None
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Invalid chat completion")
            usage = _reported_usage(payload)
            if not isinstance(payload.get("choices"), list):
                raise ValueError("Invalid chat completion")
            if payload["choices"] and isinstance(payload["choices"][0], dict):
                choice = payload["choices"][0]
                message = choice.get("message") or {}
                if choice.get("finish_reason") not in {"stop", "length", "content_filter", "refusal"} and not (
                    isinstance(message, dict) and message.get("refusal")
                ):
                    raise InvalidGenerationResponse("Groq returned an unfinished response", usage=usage)
            result = self._converter.response_from_provider(payload)
            if result["choices"] and payload["choices"][0].get("finish_reason") == "refusal":
                result["choices"][0]["finish_reason"]["reason"] = "refusal"
            return ProviderResult(result, usage)
        except (AttributeError, ConversionError, IRValidationError, KeyError, TypeError, ValueError):
            raise ProviderError("Groq returned an invalid response", usage=usage) from None

    def _translate_request(self, request: IRRequest) -> dict:
        if request["model"] != self.model:
            raise UnsupportedGenerationRequest("Groq can only use the configured model")
        if request.keys() - _REQUEST_FIELDS:
            raise UnsupportedGenerationRequest("Groq supports only text generation requests")
        if any(
            not is_message(message)
            or message["role"] not in {"system", "user", "assistant"}
            or any(not is_text_part(part) for part in message["content"])
            for message in request["messages"]
        ):
            raise UnsupportedGenerationRequest("Groq supports only system, user and assistant text messages")
        generation = request.get("generation", {})
        if "top_k" in generation:
            raise UnsupportedGenerationRequest("Groq Chat Completions does not support top_k")
        if generation.keys() - _GENERATION_FIELDS:
            raise UnsupportedGenerationRequest("Unsupported Groq generation parameters")
        if len(generation.get("stop_sequences", [])) > 4:
            raise UnsupportedGenerationRequest("Groq supports up to four stop sequences")
        if request.get("response_format", {"type": "text"})["type"] not in {"text", "json_object"}:
            raise UnsupportedGenerationRequest("Groq supports text and JSON object output in LearnSphere")

        try:
            native, warnings = self._converter.request_to_provider(request)
        except (ConversionError, IRValidationError, KeyError, TypeError, ValueError):
            raise UnsupportedGenerationRequest("Groq cannot translate this request") from None
        if warnings:
            raise UnsupportedGenerationRequest("Groq cannot preserve all request fields")

        # The OpenAI dialect adds a nullable refusal field to normal assistant history.
        for message in native["messages"]:
            if message.get("refusal") is None:
                message.pop("refusal", None)

        # Groq's reasoning controls are model-specific extensions to Chat Completions.
        if self.model in _GPT_OSS_MODELS:
            native["include_reasoning"] = False
        else:
            native["reasoning_format"] = "hidden"
        return native
