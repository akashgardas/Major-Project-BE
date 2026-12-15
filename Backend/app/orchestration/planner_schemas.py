from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

MAX_TOOLS = 8
MAX_ATTEMPTS = 3

Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300, pattern=r"^[^\x00]+$")]
Objective = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600, pattern=r"^[^\x00]+$")]
RecordId = Annotated[str, StringConstraints(min_length=1, max_length=50, pattern=r"^[A-Za-z0-9_-]+$")]


class WorkflowKind(StrEnum):
    UNDERSTAND = "understand_concept"
    IMPROVE = "improve_topic"
    WEAKNESS = "identify_weak_subtopics"
    DIAGNOSTIC = "recommend_diagnostic_assessment"
    DAILY = "recommend_daily_challenge"
    PERSONALIZED = "personalized_action_plan"


class ToolName(StrEnum):
    CONTEXT = "get_student_context"
    PERFORMANCE = "get_learning_performance"
    RETRIEVE = "retrieve_documents"
    EXPLAIN = "generate_explanation"
    ASSESS = "generate_assessment"
    RESULTS = "get_assessment_results"
    RECOMMEND = "recommend_daily_challenge"
    CHALLENGE = "create_daily_challenge"


class CreateWorkflowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: Objective
    topic: Topic | None = None
    workflow_type: WorkflowKind | None = None
    conversation_id: RecordId | None = None
    document_ids: list[RecordId] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def unique_documents(self):
        if len(self.document_ids) != len(set(self.document_ids)):
            raise ValueError("Select each document once")
        return self


class ApproveActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_id: Literal["generate_assessment", "create_daily_challenge"]


class PlanStep(BaseModel):
    id: ToolName
    description: str
    permission: Literal["read_only", "student_approval"]
    status: Literal["planned", "running", "awaiting_approval", "awaiting_student", "completed", "failed", "skipped"]
    arguments: dict[str, JsonValue]
    result: dict[str, JsonValue] | None = None


class WorkflowError(BaseModel):
    code: str
    message: str
    step_id: ToolName | None = None


class StudentParticipation(BaseModel):
    kind: Literal["submit_assessment"] = "submit_assessment"
    assessment_id: RecordId


class WorkflowResult(BaseModel):
    id: UUID
    objective: Objective
    topic: Topic
    workflow_type: WorkflowKind
    status: Literal[
        "running", "awaiting_approval", "awaiting_student", "completed", "cancelled", "failed", "expired",
    ]
    created_at: datetime
    expires_at: datetime
    plan: list[PlanStep] = Field(default_factory=list, max_length=MAX_TOOLS)
    current_step: ToolName | None = None
    completed_actions: list[ToolName] = Field(default_factory=list)
    pending_approvals: list[ToolName] = Field(default_factory=list)
    student_participation: StudentParticipation | None = None
    recommendations: list[str] = Field(default_factory=list)
    errors: list[WorkflowError] = Field(default_factory=list)
    tool_executions: int = Field(default=0, ge=0, le=MAX_TOOLS)
    inference_attempts: int = Field(default=0, ge=0, le=MAX_ATTEMPTS)
