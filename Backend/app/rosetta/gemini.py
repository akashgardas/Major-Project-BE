import os

import httpx
import httpx2
from google import genai
from google.genai import errors, types
from llm_rosetta.converters.base.errors import ConversionError
from llm_rosetta.converters.llm.google_generate import GoogleGenerateConverter
from llm_rosetta.ir.model.request import IRRequest
from llm_rosetta.ir.model.validation import ValidationError as IRValidationError

from app.rosetta.handler import (
    InvalidGenerationResponse, ProviderError, ProviderResult, ProviderTimeout, SafetyRefusal, UnsupportedGenerationRequest,
)
from app.rosetta.schemas import TokenUsage


class GeminiProvider:
    def __init__(self, client: genai.Client):
        self.client = client
        self.converter = GoogleGenerateConverter()

    @classmethod
    def from_environment(cls) -> "GeminiProvider":
        api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if not api_key:
            raise ProviderError("Gemini API credentials are missing")

        return cls(genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=types.HttpOptions(
                timeout=30_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        ))

    def generate(self, request: IRRequest, *, timeout: float | None = None) -> ProviderResult:
        try:
            native, warnings = self.converter.request_to_provider(request, output_format="sdk")
            if warnings:
                raise UnsupportedGenerationRequest("Gemini cannot preserve all request fields")
            # Validate SDK arguments before sending so unsupported config fails locally.
            native["config"] = types.GenerateContentConfig.model_validate({
                **native["config"],
                "automatic_continuation": False,
            })
            if timeout is not None:
                native["config"].http_options = types.HttpOptions(
                    timeout=max(1, int(min(timeout, 30) * 1000)),
                    retry_options=types.HttpRetryOptions(attempts=1),
                )
        except (ConversionError, IRValidationError, TypeError, ValueError, KeyError):
            raise UnsupportedGenerationRequest("Gemini cannot translate this request") from None

        try:
            response = self.client.models.generate_content(**native)
        except errors.APIError as error:
            status = error.code
            if status == 429:
                message = "Gemini rate limit reached"
            elif status in {408, 504}:
                raise ProviderTimeout("Gemini request timed out", status_code=status) from None
            else:
                message = "Gemini rejected or failed the request"
            raise ProviderError(message, status_code=status) from None
        except (httpx.TimeoutException, httpx2.TimeoutException, TimeoutError):
            raise ProviderTimeout("Gemini request timed out") from None
        except (httpx.TransportError, httpx2.TransportError):
            raise ProviderError("Gemini connection failed") from None
        except (TypeError, ValueError):
            raise ProviderError("Gemini returned an invalid response") from None

        usage = None
        try:
            metadata = response.usage_metadata
            if metadata is not None:
                usage = TokenUsage.from_reported(
                    prompt_tokens=metadata.prompt_token_count,
                    completion_tokens=metadata.candidates_token_count,
                    total_tokens=metadata.total_token_count,
                    reasoning_tokens=metadata.thoughts_token_count,
                )
            candidates = response.candidates or []
            prompt_block = response.prompt_feedback.block_reason if response.prompt_feedback else None
            finish = candidates[0].finish_reason if candidates else None
            blocked_finishes = {
                "SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY",
                "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION", "ESCALATION", "PUP_LIMITED_DISABLED",
            }
            if prompt_block not in {None, "BLOCK_REASON_UNSPECIFIED"} or finish in blocked_finishes:
                raise SafetyRefusal("Gemini blocked the response", usage=usage)
            if candidates and finish not in {"STOP", "MAX_TOKENS"}:
                raise InvalidGenerationResponse("Gemini returned an unfinished response", usage=usage)
            # JSON mode preserves opaque binary signatures as base64 for Rosetta's IR.
            ir_response = self.converter.response_from_provider(response.model_dump(mode="json", exclude_none=True))
            return ProviderResult(ir_response, usage)
        except (ConversionError, IRValidationError, TypeError, ValueError, KeyError):
            raise ProviderError("Gemini returned an invalid response", usage=usage) from None
