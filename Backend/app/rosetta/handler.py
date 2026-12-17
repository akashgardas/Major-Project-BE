from dataclasses import dataclass
from typing import Protocol, cast

from llm_rosetta.ir.model import (
    create_assistant_message,
    create_system_message,
    create_user_message,
    is_refusal_part,
    is_text_part,
)
from llm_rosetta.ir.model.configs import GenerationConfig
from llm_rosetta.ir.model.request import IRRequest
from llm_rosetta.ir.model.response import IRResponse

from app.rosetta.schemas import GenerationRequest, GenerationResponse, TokenUsage


class GenerationError(RuntimeError):
    """A generation failure safe to surface without the provider payload."""

    def __init__(self, message: str, *, usage: TokenUsage | None = None):
        super().__init__(message)
        self.usage = usage


class UnsupportedGenerationRequest(GenerationError):
    pass


class SafetyRefusal(GenerationError):
    pass


class InvalidGenerationResponse(GenerationError):
    pass


class ProviderError(GenerationError):
    def __init__(self, message: str, *, status_code: int | None = None, usage: TokenUsage | None = None):
        super().__init__(message, usage=usage)
        self.status_code = status_code


class ProviderTimeout(ProviderError):
    pass


@dataclass(frozen=True)
class ProviderResult:
    response: IRResponse
    usage: TokenUsage | None


class GenerationProvider(Protocol):
    def generate(self, request: IRRequest, *, timeout: float | None = None) -> ProviderResult: ...


_MESSAGE_BUILDERS = {
    "system": create_system_message,
    "user": create_user_message,
    "assistant": create_assistant_message,
}


def to_ir(request: GenerationRequest, *, model: str) -> IRRequest:
    ir: IRRequest = {
        "model": model,
        "messages": [_MESSAGE_BUILDERS[message.role](message.content) for message in request.messages],
    }
    generation = request.generation.model_dump(exclude_none=True)
    if generation:
        ir["generation"] = cast(GenerationConfig, generation)
    if request.response_format == "json_object":
        ir["response_format"] = {"type": "json_object"}
    return ir


class GenerationHandler:
    def __init__(self, *, model: str, provider: GenerationProvider):
        self.model = model
        self.provider = provider

    def generate(self, request: GenerationRequest, *, timeout: float | None = None) -> GenerationResponse:
        ir_request = to_ir(request, model=self.model)
        result = self.provider.generate(ir_request) if timeout is None else self.provider.generate(
            ir_request, timeout=timeout,
        )
        ir_response, usage = result.response, result.usage
        if not ir_response["choices"]:
            raise InvalidGenerationResponse("The model returned no response", usage=usage)

        choice = ir_response["choices"][0]
        reason = choice["finish_reason"]["reason"]
        if reason == "content_filter":
            raise SafetyRefusal("The model blocked the response", usage=usage)
        parts = choice["message"]["content"]
        refusal = "".join(part["refusal"] for part in parts if is_refusal_part(part))
        text = "".join(part["text"] for part in parts if is_text_part(part))
        if reason == "refusal" or refusal:
            text = refusal or text
            if not text.strip():
                raise SafetyRefusal("The model blocked the response", usage=usage)
            reason = "refusal"
        if reason not in {"stop", "length", "refusal"} or choice["message"]["role"] != "assistant":
            raise InvalidGenerationResponse("The model returned an unsupported response", usage=usage)
        if not text.strip():
            raise InvalidGenerationResponse("The model returned no text", usage=usage)

        return GenerationResponse(
            text=text,
            model=ir_response["model"] or self.model,
            finish_reason=reason,
            usage=usage,
        )
