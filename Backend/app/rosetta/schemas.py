from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

NonemptyText = Annotated[str, StringConstraints(min_length=1)]
ResponseFormat = Literal["text", "json_object"]
FinishReason = Literal[
    "stop", "length", "tool_calls", "content_filter", "refusal", "error", "cancelled"
]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Message(RequestModel):
    role: Literal["system", "user", "assistant"]
    content: NonemptyText

    @field_validator("content")
    @classmethod
    def validate_content(cls, content: str) -> str:
        if not content.strip():
            raise ValueError("Message content must contain text")
        return content


class GenerationOptions(RequestModel):
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    top_k: int | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, gt=0)
    stop_sequences: list[NonemptyText] | None = None
    seed: int | None = None


class GenerationRequest(RequestModel):
    messages: list[Message] = Field(min_length=1)
    generation: GenerationOptions = Field(default_factory=GenerationOptions)
    response_format: ResponseFormat = "text"

    @model_validator(mode="after")
    def validate_message_order(self) -> Self:
        has_user = False
        for message in self.messages:
            if message.role == "user":
                has_user = True
            if message.role == "assistant" and not has_user:
                raise ValueError("Conversation must begin with a user message")
            if message.role == "system" and has_user:
                raise ValueError("System instructions must precede conversation turns")
        if not has_user:
            raise ValueError("At least one user message is required")
        return self


class TokenUsage(BaseModel):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    reasoning_tokens: int | None = None

    @classmethod
    def from_reported(cls, **counts: object) -> Self | None:
        reported = {key: value for key, value in counts.items() if type(value) is int and 0 <= value < 2**63}
        return cls(**reported) if reported else None


class GenerationResponse(BaseModel):
    text: str
    model: str
    finish_reason: FinishReason
    usage: TokenUsage | None = None
