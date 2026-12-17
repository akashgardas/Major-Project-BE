from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.assessment_schemas import AssessmentSettings, AssessmentSummary
from app.course_schemas import CourseStatus, TopicResponse
from app.lesson_schemas import SavedLesson


class TopicAssessmentSettings(AssessmentSettings):
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmation(cls, value):
        if value is not True:
            raise ValueError("Confirm generation before creating a topic assessment")
        return value


class TopicTutorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_ids: list[UUID] = Field(default_factory=list, max_length=5)


class TopicMastery(BaseModel):
    status: Literal["insufficient_evidence", "developing", "mastered"]
    threshold: float
    minimum_questions: int
    evidence: AssessmentSummary | None


class TopicLearning(BaseModel):
    course_id: str
    course_title: str
    course_status: CourseStatus
    topic: TopicResponse
    lesson: SavedLesson | None
    mastery: TopicMastery
    assessments: list[AssessmentSummary]


class ActiveCourseProgress(BaseModel):
    course_id: str
    title: str
    required_topics: int
    completed_required_topics: int
    percentage: float


class TopicActivity(BaseModel):
    course_id: str
    course_title: str
    topic_id: str
    topic_title: str
    kind: Literal["lesson_generated", "topic_progress", "assessment_submitted"]
    occurred_at: datetime


class DashboardLearning(BaseModel):
    active_course_count: int
    completed_topics: int
    courses: list[ActiveCourseProgress]
    recent_activity: list[TopicActivity]
