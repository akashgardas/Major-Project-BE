from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

CourseStatus = Literal["active", "archived"]
TopicStatus = Literal["not_started", "in_progress", "completed"]
NodeKind = Literal["stage", "group", "topic"]
NodeId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
Title = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"^[^\x00]+$")]
Description = Annotated[str, StringConstraints(min_length=1, max_length=600, pattern=r"^[^\x00]+$")]
Level = Annotated[str, StringConstraints(min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
Duration = Annotated[int, Field(ge=1, le=3650)]
StudyTime = Annotated[int, Field(ge=1, le=1440)]
MAX_NODES = 48
MAX_PREREQUISITES = 6
MAX_ROADMAP_RESPONSE_CHARS = 60_000


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class CoursePreferences(InputModel):
    title: Title
    subject: Title
    current_knowledge_level: Level
    target_knowledge_level: Level
    learning_objective: Description
    duration_days: Duration | None = None
    daily_study_minutes: StudyTime | None = None


class CourseUpdate(InputModel):
    title: Title | None = None
    subject: Title | None = None
    current_knowledge_level: Level | None = None
    target_knowledge_level: Level | None = None
    learning_objective: Description | None = None
    duration_days: Duration | None = None
    daily_study_minutes: StudyTime | None = None

    @model_validator(mode="after")
    def require_text_values(self) -> Self:
        for field in self.model_fields_set - {"duration_days", "daily_study_minutes"}:
            if getattr(self, field) is None:
                raise ValueError("Text preferences cannot be null when supplied")
        return self


class CourseResponse(CoursePreferences):
    id: UUID = Field(strict=False)
    status: CourseStatus
    created_at: datetime
    updated_at: datetime


class GeneratedNode(InputModel):
    id: NodeId
    title: Title
    description: Description
    kind: NodeKind
    parent_id: NodeId | None
    learning_objectives: list[Title] = Field(min_length=1, max_length=4)
    prerequisite_ids: list[NodeId] = Field(max_length=MAX_PREREQUISITES)
    required: bool
    order: int = Field(ge=1, le=MAX_NODES)


class GeneratedRoadmap(InputModel):
    nodes: list[GeneratedNode] = Field(min_length=2, max_length=MAX_NODES)
    entry_topic_ids: list[NodeId] = Field(min_length=1, max_length=MAX_NODES)


class TopicProgressUpdate(InputModel):
    status: TopicStatus


class TopicResponse(GeneratedNode):
    is_entry: bool
    status: TopicStatus
    progress_updated_at: datetime | None


class RoadmapEdge(BaseModel):
    id: str
    source: NodeId
    target: NodeId
    kind: Literal["hierarchy", "prerequisite"]


class RoadmapResponse(BaseModel):
    course_id: UUID
    nodes: list[TopicResponse]
    edges: list[RoadmapEdge]
    entry_topic_ids: list[NodeId]


class CourseProgress(BaseModel):
    course_id: UUID
    required_topics: int
    completed_required_topics: int
    percentage: float
