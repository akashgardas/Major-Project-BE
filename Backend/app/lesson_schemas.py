from datetime import datetime
from typing import Annotated

from pydantic import Field, StringConstraints

from app.course_schemas import InputModel, Title

LessonText = Annotated[str, StringConstraints(min_length=1, max_length=1600, pattern=r"^[^\x00]+$")]
MAX_LESSON_RESPONSE_CHARS = 24_000


class PracticalExample(InputModel):
    title: Title
    explanation: LessonText


class CodeExample(PracticalExample):
    language: Title
    code: Annotated[str, StringConstraints(min_length=1, max_length=2600, pattern=r"^[^\x00]+$")]


class LessonContent(InputModel):
    explanation: list[LessonText] = Field(min_length=1, max_length=6)
    learning_objectives: list[LessonText] = Field(min_length=1, max_length=5)
    practical_examples: list[PracticalExample] = Field(min_length=1, max_length=5)
    code_examples: list[CodeExample] = Field(max_length=3)
    important_concepts: list[LessonText] = Field(min_length=1, max_length=8)
    common_mistakes: list[LessonText] = Field(min_length=1, max_length=6)
    summary: LessonText
    revision_points: list[LessonText] = Field(min_length=1, max_length=6)


class SavedLesson(LessonContent):
    generated_at: datetime
