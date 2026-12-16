from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.assessment_schemas import AssessmentQuestionResponse, GradedQuestionResponse, SubmittedAnswer
from app.services.question_generation import Difficulty

Duration = Literal[7, 15, 30]
QuestionsPerDay = Literal[1, 3, 5, 10]
ChallengeStatus = Literal["active", "completed", "expired", "cancelled"]
NotificationKind = Literal["quiz_available", "two_days_remaining", "final_day", "challenge_completed", "challenge_expired"]


class ExtendChallengeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    duration_days: Duration

    @field_validator("duration_days", mode="before")
    @classmethod
    def validate_integer(cls, value):
        if type(value) is not int:
            raise ValueError("Expected an integer")
        return value


class ChallengeSettings(ExtendChallengeRequest):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_default=True)

    questions_per_day: QuestionsPerDay
    difficulty: Difficulty
    timezone: str = Field(default="Asia/Kolkata", min_length=1, max_length=64)

    @field_validator("questions_per_day", mode="before")
    @classmethod
    def validate_question_count(cls, value):
        return cls.validate_integer(value)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use a valid IANA timezone") from None
        return value


class CreateChallengeRequest(ChallengeSettings):
    topic: str = Field(min_length=1, max_length=300)

    @field_validator("topic")
    @classmethod
    def validate_topic(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Topic must not contain null characters")
        return value


class SubmitDailyQuizRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: list[SubmittedAnswer] = Field(min_length=1, max_length=10)


class ChallengeResponse(BaseModel):
    id: str
    topic: str
    difficulty: Difficulty
    questions_per_day: QuestionsPerDay
    duration_days: int
    timezone: str
    status: ChallengeStatus
    starts_on: date
    ends_on: date
    closed_on: date | None
    completed_days: int
    remaining_days: int
    progress_percent: float
    accuracy: float | None
    current_streak: int
    longest_streak: int


class DailyQuizSummary(BaseModel):
    id: str
    challenge_id: str
    quiz_date: date
    difficulty: Difficulty
    question_count: int
    status: Literal["pending", "submitted", "missed", "closed"]
    submitted_at: datetime | None = None
    correct_count: int | None = None
    accuracy: float | None = None


class DailyQuizResponse(DailyQuizSummary):
    questions: list[AssessmentQuestionResponse]


class DailyQuizResult(DailyQuizSummary):
    status: Literal["submitted"]
    submitted_at: datetime
    correct_count: int
    accuracy: float
    questions: list[GradedQuestionResponse]


class ScheduleInterval(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    starts_on: date
    ends_on: date


class ChallengeDetail(ChallengeResponse):
    quizzes: list[DailyQuizSummary]
    scheduled_intervals: list[ScheduleInterval]


class NotificationResponse(BaseModel):
    id: str
    challenge_id: str
    kind: NotificationKind
    local_date: date
    message: str
    created_at: datetime
    read_at: datetime | None
