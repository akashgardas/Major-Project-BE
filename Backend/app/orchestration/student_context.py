"""Typed, bounded data used by educational generation."""

from collections.abc import Callable, Iterable
from typing import Literal, Protocol

from pydantic import BaseModel, Field

Difficulty = Literal["easy", "medium", "hard"]


class LearningPreferences(BaseModel):
    educational_level: str | None = None
    interests: list[str] = Field(default_factory=list)
    learning_goal: str | None = None
    preferred_difficulty: Difficulty | None = None


class MemoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class TopicPerformance(BaseModel):
    topic: str
    accuracy: float


class AssessmentContext(BaseModel):
    recent_performance: list[TopicPerformance] = Field(default_factory=list)
    weak_subtopics: list[str] = Field(default_factory=list)


class TopicLearningContext(BaseModel):
    subject: str
    course_objective: str
    current_level: str
    target_level: str
    daily_study_minutes: int | None = None
    topic_title: str
    topic_description: str
    topic_objectives: list[str]
    preferences: LearningPreferences
    assessment: AssessmentContext


class TutorContext(BaseModel):
    preferences: LearningPreferences
    history: list[MemoryTurn]
    weak_subtopics: list[str] = Field(default_factory=list)
    course_topic: TopicLearningContext | None = None


class RagContext(BaseModel):
    preferences: LearningPreferences
    history: list[MemoryTurn]
    document_ids: frozenset[str] = Field(exclude=True, repr=False)
    course_topic: TopicLearningContext | None = None


class DailyQuizContext(BaseModel):
    recent_accuracy: list[float]
    difficulty: Difficulty
    prior_questions: list[str] = Field(exclude=True, repr=False)
    course_topic: TopicLearningContext | None = None


class DocumentExcerpt(BaseModel):
    reference: int
    content: str


class RetrievedDocument(Protocol):
    page_content: str
    metadata: dict


def document_context(
    documents: Iterable[RetrievedDocument],
    *,
    allowed_document_ids: frozenset[str] | None,
    redact: Callable[[str], str],
    limit: int,
) -> tuple[list[DocumentExcerpt], list[dict]]:
    excerpts = []
    sources = []
    remaining = 9_000
    for document in documents:
        if len(excerpts) >= min(limit, 6) or remaining <= 0:
            break
        if allowed_document_ids is not None:
            document_id = document.metadata.get("document_id")
            if not isinstance(document_id, str) or document_id not in allowed_document_ids:
                continue
        content = redact(document.page_content).strip()[:min(1_600, remaining)]
        if not content:
            continue
        reference = len(excerpts) + 1
        excerpts.append(DocumentExcerpt(reference=reference, content=content))
        sources.append({**document.metadata, "reference": reference})
        remaining -= len(content)
    return excerpts, sources
