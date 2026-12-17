from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.course_schemas import CoursePreferences, GeneratedRoadmap
from app.lesson_schemas import LessonContent
from app.models import Student
from app.orchestration.convergence import GenerationBudget
from app.orchestration.planner_models import PlannerWorkflow
from app.orchestration.planner_policy import (
    add_step, apply_challenge_recommendation, classify, find_step, initial_plan, select_next_step,
)
from app.orchestration.planner_schemas import (
    MAX_ATTEMPTS, MAX_TOOLS, CreateWorkflowRequest, PlanStep, StudentParticipation, ToolName,
    WorkflowError, WorkflowResult,
)
from app.orchestration.tool_registry import ToolSession, execute_tool, get_submitted_assessment, prepare_diagnostic
from app.rosetta.handler import GenerationError
from app.services.conversation_service import get_conversation
from app.services.daily_quiz_service import ActiveChallengeConflict, as_utc, student_transaction, utc_now
from app.services.document_service import get_document
from app.services.question_generation import QuestionGenerationError
from app.services.roadmap_generation import generate_roadmap
from app.services.lesson_generation import generate_lesson

WORKFLOW_TTL = timedelta(days=7)
RUN_TTL = timedelta(minutes=2)
MAX_STORED_WORKFLOWS = 30


class PlannerConflict(ValueError):
    pass


class PlannerNotFound(LookupError):
    pass


class BudgetExceeded(ValueError):
    pass


def _stop(result: WorkflowResult) -> None:
    result.pending_approvals = []
    result.student_participation = None
    result.current_step = None
    for step in result.plan:
        if step.status in {"planned", "running", "awaiting_approval", "awaiting_student"}:
            step.status = "skipped"


def _fail(result: WorkflowResult, code: str, message: str) -> None:
    step = find_step(result, result.current_step)
    if step:
        step.status = "failed"
    result.errors.append(WorkflowError(code=code, message=message, step_id=result.current_step))
    result.status = "failed"
    _stop(result)


def _save(row: PlannerWorkflow, result: WorkflowResult, now: datetime) -> None:
    row.snapshot = result.model_dump(mode="json")
    row.run_until = now + RUN_TTL if result.status == "running" else None


def _read(row: PlannerWorkflow, now: datetime) -> WorkflowResult:
    result = WorkflowResult.model_validate(row.snapshot)
    if now >= as_utc(row.expires_at):
        result.status = "expired"
        _stop(result)
    elif result.status == "running" and now >= as_utc(row.run_until):
        _fail(result, "execution_interrupted", "Execution did not finish before the workflow deadline.")
    return result


def _reserve_tool(result: WorkflowResult, step: PlanStep) -> None:
    result.current_step = step.id
    if result.tool_executions >= MAX_TOOLS:
        raise BudgetExceeded
    result.tool_executions += 1
    step.status = "running"


def _complete_tool(result: WorkflowResult, step: PlanStep, output) -> None:
    step.result = output.model_dump(mode="json")
    step.status = "completed"
    result.completed_actions.append(step.id)
    result.current_step = None


def _record_failure(result: WorkflowResult, error: Exception) -> None:
    if isinstance(error, BudgetExceeded):
        _fail(result, "budget_exhausted", "The workflow reached its execution limit.")
    elif isinstance(error, ActiveChallengeConflict):
        _fail(result, "active_challenge", "You already have an active daily quiz challenge.")
    elif isinstance(error, (GenerationError, QuestionGenerationError)):
        _fail(result, "generation_failed", "The educational content could not be generated.")
    else:
        _fail(result, "tool_failed", "The educational tool could not complete this step.")


_TOOL_FAILURES = (GenerationError, QuestionGenerationError, LookupError, ValueError, OSError)


class Planner:
    """Execute the shared educational policy for one authenticated request."""

    def __init__(self, db: Session, student: Student):
        self.db = db
        self.student = student
        self.student_id = student.id

    def _owned(self, workflow_id: UUID) -> PlannerWorkflow:
        row = self.db.scalar(select(PlannerWorkflow).where(
            PlannerWorkflow.id == str(workflow_id), PlannerWorkflow.student_id == self.student_id,
        ))
        if row is None:
            raise PlannerNotFound("Workflow not found")
        return row

    def _curriculum_budget(self) -> GenerationBudget:
        return GenerationBudget(
            monotonic() + min(45, settings.LLM_EXECUTION_DEADLINE_SECONDS),
            min(MAX_ATTEMPTS, settings.LLM_MAX_GENERATION_ATTEMPTS),
            allow_judge=False,
        )

    def prepare_lesson(self, course_id: str, topic_id: str) -> LessonContent:
        budget = self._curriculum_budget()
        context = ToolSession(self.db, self.student, budget).state.course_topic(course_id, topic_id)
        self.db.rollback()
        return generate_lesson(context, budget=budget)

    def prepare_roadmap(self, preferences: CoursePreferences) -> GeneratedRoadmap:
        budget = self._curriculum_budget()
        session = ToolSession(self.db, self.student, budget)
        safe_preferences = {
            field: session.state.redact(value) if isinstance(value, str) else value
            for field, value in preferences.model_dump(exclude_none=True).items()
        }
        arguments = {"topic": preferences.subject}
        context = execute_tool(ToolName.CONTEXT, arguments, session)
        performance = execute_tool(ToolName.PERFORMANCE, arguments, session)
        learning_context = {
            "preferences": context.preferences.model_dump(exclude_defaults=True),
            "assessment": performance.model_dump(exclude_defaults=True),
        }
        self.db.rollback()
        return generate_roadmap(safe_preferences, learning_context, budget=budget)

    def _session(self, result: WorkflowResult) -> ToolSession:
        attempts = min(MAX_ATTEMPTS - result.inference_attempts, settings.LLM_MAX_GENERATION_ATTEMPTS)
        deadline = monotonic() + min(45, settings.LLM_EXECUTION_DEADLINE_SECONDS)
        return ToolSession(self.db, self.student, GenerationBudget(deadline, attempts, allow_judge=False))

    def _run_read_step(self, result: WorkflowResult, step: PlanStep, session: ToolSession) -> None:
        _reserve_tool(result, step)
        if step.id == ToolName.EXPLAIN and session.budget.remaining_attempts <= 0:
            raise BudgetExceeded
        output = execute_tool(step.id, step.arguments, session)
        _complete_tool(result, step, output)
        if step.id == ToolName.RECOMMEND:
            apply_challenge_recommendation(result, output)

    def _advance(self, result: WorkflowResult, session: ToolSession) -> None:
        select_next_step(result)
        if result.status == "running":
            self._run_read_step(result, find_step(result, ToolName.RECOMMEND), session)

    def create(self, request: CreateWorkflowRequest) -> WorkflowResult:
        kind, topic = classify(request)
        workflow_id = uuid4()
        with student_transaction(self.db, self.student_id) as now:
            try:
                if request.conversation_id:
                    get_conversation(self.db, self.student_id, request.conversation_id)
                for document_id in request.document_ids:
                    if get_document(self.db, self.student_id, document_id).status != "ready":
                        raise PlannerConflict("Selected document is not ready")
            except LookupError:
                raise PlannerNotFound("Selected learning resource not found") from None
            self.db.execute(delete(PlannerWorkflow).where(
                PlannerWorkflow.student_id == self.student_id, PlannerWorkflow.expires_at <= now,
            ))
            count = self.db.scalar(select(func.count()).select_from(PlannerWorkflow).where(
                PlannerWorkflow.student_id == self.student_id,
            ))
            if count >= MAX_STORED_WORKFLOWS:
                raise PlannerConflict("Workflow storage limit reached. Try again after an older workflow expires.")
            result = WorkflowResult(
                id=workflow_id, objective=request.objective, topic=topic, workflow_type=kind,
                status="running", created_at=now, expires_at=now + WORKFLOW_TTL,
            )
            initial_plan(result, request)
            result.current_step = result.plan[0].id
            row = PlannerWorkflow(id=str(workflow_id), student_id=self.student_id, expires_at=result.expires_at)
            _save(row, result, now)
            self.db.add(row)

        session = self._session(result)
        initial_attempts = session.budget.remaining_attempts
        try:
            for step in result.plan:
                self._run_read_step(result, step, session)
            self._advance(result, session)
        except _TOOL_FAILURES as error:
            _record_failure(result, error)
        result.inference_attempts += initial_attempts - session.budget.remaining_attempts

        with student_transaction(self.db, self.student_id) as now:
            row = self._owned(workflow_id)
            current = _read(row, now)
            if current.status != "running":
                return current
            _save(row, result, now)
        return result

    def status(self, workflow_id: UUID) -> WorkflowResult:
        return _read(self._owned(workflow_id), utc_now())

    def approve(self, workflow_id: UUID, action: ToolName) -> WorkflowResult:
        with student_transaction(self.db, self.student_id) as now:
            row = self._owned(workflow_id)
            result = _read(row, now)
            step = find_step(result, action)
            if step and step.permission == "student_approval" and step.status in {"running", "completed", "failed"}:
                return result
            if result.status != "awaiting_approval" or action not in result.pending_approvals:
                raise PlannerConflict("This step is not awaiting approval")
            try:
                _reserve_tool(result, step)
                result.pending_approvals = []
                if action == ToolName.CHALLENGE:
                    self._commit_action(result, step, self._session(result), now)
                elif result.inference_attempts >= MAX_ATTEMPTS:
                    raise BudgetExceeded
                else:
                    result.status = "running"
            except _TOOL_FAILURES as error:
                _record_failure(result, error)
            _save(row, result, now)
        if result.status != "running":
            return result

        session = self._session(result)
        initial_attempts = session.budget.remaining_attempts
        try:
            session.generated = prepare_diagnostic(session, step.arguments, action)
        except _TOOL_FAILURES as error:
            _record_failure(result, error)
        result.inference_attempts += initial_attempts - session.budget.remaining_attempts
        with student_transaction(self.db, self.student_id) as now:
            row = self._owned(workflow_id)
            current = _read(row, now)
            if current.status != "running":
                return current
            if result.status == "running":
                try:
                    self._commit_action(result, step, session, now)
                except _TOOL_FAILURES as error:
                    _record_failure(result, error)
            _save(row, result, now)
        return result

    def _commit_action(
        self, result: WorkflowResult, step: PlanStep, session: ToolSession, now: datetime,
    ) -> None:
        session.now = now
        with self.db.begin_nested():
            output = execute_tool(step.id, step.arguments, session, approved_step=step.id)
            if step.id == ToolName.ASSESS:
                waiting = add_step(result, ToolName.RESULTS, assessment_id=output.id)
                participation = StudentParticipation(assessment_id=output.id)
            _complete_tool(result, step, output)
            if step.id == ToolName.ASSESS:
                waiting.status = "awaiting_student"
                result.status = "awaiting_student"
                result.current_step = waiting.id
                result.student_participation = participation
            else:
                result.status = "completed"

    def resume(self, workflow_id: UUID) -> WorkflowResult:
        with student_transaction(self.db, self.student_id) as now:
            row = self._owned(workflow_id)
            result = _read(row, now)
            if result.status != "awaiting_student":
                return result
            assessment_id = result.student_participation.assessment_id
            if get_submitted_assessment(self.db, self.student_id, assessment_id) is None:
                return result
            session = self._session(result)
            result.student_participation = None
            result.status = "running"
            try:
                self._run_read_step(result, find_step(result, ToolName.RESULTS), session)
                self._advance(result, session)
            except _TOOL_FAILURES as error:
                _record_failure(result, error)
            _save(row, result, now)
        return result

    def cancel(self, workflow_id: UUID) -> WorkflowResult:
        with student_transaction(self.db, self.student_id) as now:
            row = self._owned(workflow_id)
            result = _read(row, now)
            if result.status in {"running", "awaiting_student", "awaiting_approval"}:
                result.status = "cancelled"
                _stop(result)
                _save(row, result, now)
        return result
