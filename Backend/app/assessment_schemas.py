from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.question_generation import Difficulty, OptionIndex


class AssessmentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    difficulty: Difficulty
    question_count: Literal[5, 10, 15, 20]

    @field_validator("question_count", mode="before")
    @classmethod
    def require_integer_count(cls, count):
        if type(count) is not int:
            raise ValueError("Question count must be an integer")
        return count


class GenerateAssessmentRequest(AssessmentSettings):
    topic: str = Field(min_length=1, max_length=300)

    @field_validator("topic")
    @classmethod
    def validate_topic(cls, topic: str) -> str:
        if "\x00" in topic:
            raise ValueError("Topic must not contain null characters")
        return topic


class SubmittedAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(min_length=1, max_length=50)
    selected_option: OptionIndex


class SubmitAssessmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answers: list[SubmittedAnswer] = Field(min_length=1, max_length=20)


class AssessmentQuestionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    question_text: str
    options: list[str]
    subtopic: str
    difficulty: Difficulty


class AssessmentSummary(BaseModel):
    id: str
    topic: str
    difficulty: Difficulty
    question_count: int
    created_at: datetime
    status: Literal["pending", "submitted"]
    submitted_at: datetime | None = None
    correct_count: int | None = None
    accuracy: float | None = None

    @field_validator("created_at", "submitted_at")
    @classmethod
    def use_utc(cls, timestamp: datetime | None) -> datetime | None:
        if timestamp is None:
            return None
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(timezone.utc)


class AssessmentResponse(AssessmentSummary):
    questions: list[AssessmentQuestionResponse]


class GradedQuestionResponse(AssessmentQuestionResponse):
    selected_option: OptionIndex
    correct_option: OptionIndex
    is_correct: bool
    explanation: str


class SubtopicAccuracyResponse(BaseModel):
    subtopic: str
    correct_count: int
    question_count: int
    accuracy: float


class AssessmentResultResponse(AssessmentSummary):
    status: Literal["submitted"]
    submitted_at: datetime
    correct_count: int
    accuracy: float
    questions: list[GradedQuestionResponse]
    subtopic_accuracy: list[SubtopicAccuracyResponse]
    revision_recommendations: list[str]
