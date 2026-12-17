from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.assessment_schemas import AssessmentSummary, GenerateAssessmentRequest
from app.daily_quiz_models import DailyQuizChallenge
from app.daily_quiz_schemas import ChallengeResponse, CreateChallengeRequest
from app.models import Assessment, AssessmentResult, Student
from app.orchestration.convergence import GenerationBudget
from app.orchestration.planner_schemas import Objective, RecordId, ToolName, Topic
from app.orchestration.student_context import (
    AssessmentContext, Difficulty, DocumentExcerpt, LearningPreferences, RagContext, TutorContext, document_context,
)
from app.orchestration.student_state import StudentState
from app.services.assessment_service import prepare_assessment, store_assessment, summarize
from app.services.conversation_service import get_conversation
from app.services.daily_quiz_service import adaptive_difficulty, local_date, store_challenge, utc_now
from app.services.dashboard_service import summarize_weak_subtopics
from app.services.document_retriever import retrieve_context
from app.services.document_service import get_multiple_document_retriever
from app.services.question_generation import GeneratedQuestion
from app.services.rag_service import explain_excerpts
from app.services.tutor_generation import explain_question


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TopicInput(ToolInput):
    topic: Topic


class ContextInput(TopicInput):
    conversation_id: RecordId | None = None


class ContextOutput(BaseModel):
    preferences: LearningPreferences
    recent_turns: int


class RetrievalInput(TopicInput):
    document_ids: list[RecordId] = Field(min_length=1, max_length=5)


class DocumentReference(BaseModel):
    reference: int
    document_id: RecordId


class RetrievalOutput(BaseModel):
    sources: list[DocumentReference]
    excerpts: list[DocumentExcerpt] = Field(exclude=True)


class ExplanationInput(ContextInput):
    objective: Objective


class ExplanationOutput(BaseModel):
    text: str = Field(max_length=8000)
    source_references: list[int]


class AssessmentInput(ToolInput):
    assessment_id: RecordId


class AssessmentEvidence(BaseModel):
    assessment: AssessmentSummary
    weak_subtopics: list[str]


class RecommendationInput(TopicInput):
    difficulty: Difficulty
    observed_accuracy: list[float] = Field(max_length=3)
    focus_subtopics: list[str] = Field(max_length=4)


class ChallengeRecommendation(BaseModel):
    proposed_challenge: CreateChallengeRequest
    focus_subtopics: list[str]
    active_challenge_id: RecordId | None = None


@dataclass
class ToolSession:
    db: Session
    student: Student
    budget: GenerationBudget
    state: StudentState = field(init=False)
    student_id: str = field(init=False)
    retrieval: RetrievalOutput | None = None
    generated: list[GeneratedQuestion] | None = None
    now: datetime = field(default_factory=utc_now)

    def __post_init__(self):
        self.student_id = self.student.id
        self.state = StudentState(self.db, self.student)

    def tutor_context(self, args: ContextInput) -> TutorContext | RagContext:
        topic = self.state.redact(args.topic)
        if args.conversation_id:
            conversation = get_conversation(self.db, self.student_id, args.conversation_id)
            return self.state.tutor(conversation, topic)
        return TutorContext(
            preferences=self.state.learning_preferences(topic),
            history=[],
            weak_subtopics=self.state.assessment(topic).weak_subtopics,
        )


def student_context(session: ToolSession, args: ContextInput) -> ContextOutput:
    if args.conversation_id is None:
        return ContextOutput(preferences=session.state.learning_preferences(session.state.redact(args.topic)), recent_turns=0)
    context = session.tutor_context(args)
    return ContextOutput(preferences=context.preferences, recent_turns=len(context.history))


def learning_performance(session: ToolSession, args: TopicInput) -> AssessmentContext:
    return session.state.assessment(session.state.redact(args.topic))


def retrieve_documents(session: ToolSession, args: RetrievalInput) -> RetrievalOutput:
    retriever = get_multiple_document_retriever(session.db, session.student_id, args.document_ids)
    session.db.rollback()
    candidates = retrieve_context(retriever, session.state.redact(args.topic), k=6)
    excerpts, sources = document_context(
        candidates, allowed_document_ids=frozenset(args.document_ids), redact=session.state.redact, limit=6,
    )
    session.retrieval = RetrievalOutput(
        excerpts=excerpts,
        sources=[DocumentReference(reference=row["reference"], document_id=row["document_id"]) for row in sources],
    )
    return session.retrieval


def generate_explanation(session: ToolSession, args: ExplanationInput) -> ExplanationOutput:
    context = session.tutor_context(args)
    topic = session.state.redact(args.topic)
    objective = session.state.redact(args.objective)
    question = f"Explain {topic} for this learning objective: {objective}"
    history = [turn.model_dump() for turn in context.history]
    session.db.rollback()
    retrieval = session.retrieval
    if retrieval and retrieval.excerpts:
        text = explain_excerpts(
            question, topic, retrieval.excerpts, history,
            RagContext(preferences=context.preferences, history=[], document_ids=frozenset()),
            session.state.redact, session.budget,
        )
    elif retrieval is not None:
        text = "No relevant excerpts were found in the selected documents."
    else:
        tutor = TutorContext(
            preferences=context.preferences, history=context.history,
            weak_subtopics=context.weak_subtopics if isinstance(context, TutorContext) else [],
        )
        text = explain_question(question, student_context=tutor, budget=session.budget)
    return ExplanationOutput(
        text=session.state.redact(text)[:8000],
        source_references=[source.reference for source in retrieval.sources] if retrieval else [],
    )


def get_submitted_assessment(db: Session, student_id: str, assessment_id: str):
    return db.execute(
        select(Assessment, AssessmentResult)
        .join(AssessmentResult, AssessmentResult.assessment_id == Assessment.id)
        .where(Assessment.id == assessment_id, Assessment.student_id == student_id)
    ).one_or_none()


def assessment_results(session: ToolSession, args: AssessmentInput) -> AssessmentEvidence:
    row = get_submitted_assessment(session.db, session.student_id, args.assessment_id)
    if row is None:
        raise LookupError("Assessment results are unavailable")
    assessment, result = row
    weak = summarize_weak_subtopics([result.subtopic_accuracy], limit=4)
    return AssessmentEvidence(
        assessment=summarize(assessment, result),
        weak_subtopics=[session.state.redact(item.subtopic)[:120] for item in weak],
    )


def recommend_daily_challenge(session: ToolSession, args: RecommendationInput) -> ChallengeRecommendation:
    active = session.db.scalar(select(DailyQuizChallenge).where(
        DailyQuizChallenge.student_id == session.student_id, DailyQuizChallenge.status == "active",
    ))
    active_id = active.id if active and local_date(session.now, active.timezone) <= active.ends_on else None
    focus = args.focus_subtopics
    topic = args.topic
    if focus and focus[0].casefold() != topic.casefold():
        topic = f"{topic[:175]} (focus on {focus[0][:110]})"
    return ChallengeRecommendation(
        proposed_challenge=CreateChallengeRequest(
            topic=topic, duration_days=7, questions_per_day=3,
            difficulty=adaptive_difficulty(args.difficulty, args.observed_accuracy),
        ),
        focus_subtopics=focus, active_challenge_id=active_id,
    )


def generate_assessment(session: ToolSession, args: GenerateAssessmentRequest) -> AssessmentSummary:
    if session.generated is None:
        raise ToolRejected("Assessment preparation is required")
    response = store_assessment(session.db, session.student_id, args, session.generated)
    return AssessmentSummary.model_validate(response.model_dump())


def create_daily_challenge(session: ToolSession, args: CreateChallengeRequest) -> ChallengeResponse:
    return store_challenge(session.db, session.student_id, args, session.now)


class ToolRejected(ValueError):
    pass


@dataclass(frozen=True)
class ToolSpec:
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Callable[[ToolSession, BaseModel], BaseModel]
    permission: Literal["read_only", "student_approval"] = "read_only"


TOOLS = MappingProxyType({
    ToolName.CONTEXT: ToolSpec("Read relevant learning preferences and available Tutor memory.", ContextInput,
                               ContextOutput, student_context),
    ToolName.PERFORMANCE: ToolSpec("Read recorded assessment performance for the topic.", TopicInput,
                                   AssessmentContext, learning_performance),
    ToolName.RETRIEVE: ToolSpec("Retrieve excerpts from selected student-owned documents.", RetrievalInput,
                                RetrievalOutput, retrieve_documents),
    ToolName.EXPLAIN: ToolSpec("Explain the concept through the existing Tutor generation service.", ExplanationInput,
                               ExplanationOutput, generate_explanation),
    ToolName.ASSESS: ToolSpec("Create a five-question diagnostic assessment.", GenerateAssessmentRequest,
                              AssessmentSummary, generate_assessment, "student_approval"),
    ToolName.RESULTS: ToolSpec("Read the submitted diagnostic and identify missed subtopics.", AssessmentInput,
                               AssessmentEvidence, assessment_results),
    ToolName.RECOMMEND: ToolSpec("Recommend targeted daily practice from available evidence.", RecommendationInput,
                                 ChallengeRecommendation, recommend_daily_challenge),
    ToolName.CHALLENGE: ToolSpec("Create the recommended daily quiz challenge.", CreateChallengeRequest,
                                 ChallengeResponse, create_daily_challenge, "student_approval"),
})


def checked_input(name: str, arguments: dict, *, approved_step: ToolName | None = None):
    spec = TOOLS.get(name)
    if spec is None:
        raise ToolRejected("Unknown educational tool")
    if spec.permission == "student_approval" and name != approved_step:
        raise ToolRejected("Student approval is required")
    return spec, spec.input_model.model_validate(arguments)


def execute_tool(name: str, arguments: dict, session: ToolSession, *, approved_step: ToolName | None = None):
    spec, payload = checked_input(name, arguments, approved_step=approved_step)
    output = spec.handler(session, payload)
    return spec.output_model.model_validate(output)


def prepare_diagnostic(session: ToolSession, arguments: dict, approved_step: ToolName):
    _, payload = checked_input(ToolName.ASSESS, arguments, approved_step=approved_step)
    return prepare_assessment(session.db, session.student, payload, budget=session.budget)
