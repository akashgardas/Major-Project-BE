from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.schemas import StudentResponse
from app.services.daily_quiz_service import as_utc
from app.services.question_generation import Difficulty


Interest = Annotated[str, StringConstraints(min_length=1, max_length=80)]


class StudentProfile(StudentResponse):
    created_at: datetime | None
    educational_level: str | None
    interests: list[str] | None
    learning_goals: str | None
    preferred_difficulty: Difficulty | None
    daily_learning_target: int | None

    _utc_created_at = field_validator("created_at")(as_utc)


class UpdateStudentProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=2, max_length=120)
    educational_level: str | None = Field(default=None, min_length=1, max_length=120)
    interests: list[Interest] | None = Field(default=None, max_length=20)
    learning_goals: str | None = Field(default=None, min_length=1, max_length=2000)
    preferred_difficulty: Difficulty | None = None
    daily_learning_target: int | None = Field(default=None, strict=True, ge=1, le=1440)

    @field_validator("name")
    @classmethod
    def require_name(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Name cannot be cleared")
        return value

    @field_validator("name", "educational_level", "learning_goals", "interests")
    @classmethod
    def validate_text(cls, value):
        texts = value if isinstance(value, list) else [value]
        if any(text is not None and "\x00" in text for text in texts):
            raise ValueError("Text must not contain null characters")
        return value
