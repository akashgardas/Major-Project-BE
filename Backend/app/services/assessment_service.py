from sqlalchemy import select
from sqlalchemy.orm import Session

from app.assessment_schemas import (
    AssessmentQuestionResponse, AssessmentResponse, AssessmentSummary, GenerateAssessmentRequest,
)
from app.models import Assessment, AssessmentQuestion, AssessmentResult, Student
from app.orchestration.convergence import GenerationBudget
from app.orchestration.student_state import StudentState
from app.services.question_generation import GeneratedQuestion, generate_questions


def summarize(assessment: Assessment, result: AssessmentResult | None) -> AssessmentSummary:
    return AssessmentSummary(
        id=assessment.id,
        topic=assessment.topic,
        difficulty=assessment.difficulty,
        question_count=assessment.question_count,
        created_at=assessment.created_at,
        status="submitted" if result else "pending",
        submitted_at=result.submitted_at if result else None,
        correct_count=result.correct_count if result else None,
        accuracy=result.accuracy if result else None,
    )


def prepare_assessment(
    db: Session, student: Student, payload: GenerateAssessmentRequest, *, budget: GenerationBudget | None = None,
    course_topic_ids: tuple[str, str] | None = None,
) -> list[GeneratedQuestion]:
    state = StudentState(db, student)
    topic = state.redact(payload.topic)
    course_topic = state.course_topic(*course_topic_ids) if course_topic_ids else None
    context = course_topic.assessment if course_topic else state.assessment(topic)
    db.rollback()
    return generate_questions(
        topic, payload.difficulty, payload.question_count, student_context=context, budget=budget,
        course_topic=course_topic,
    )


def get_questions(db: Session, assessment_id: str):
    return db.scalars(select(AssessmentQuestion).where(
        AssessmentQuestion.assessment_id == assessment_id,
    ).order_by(AssessmentQuestion.position)).all()


def assessment_response(db: Session, assessment: Assessment, result: AssessmentResult | None) -> AssessmentResponse:
    return AssessmentResponse(
        **summarize(assessment, result).model_dump(),
        questions=[AssessmentQuestionResponse.model_validate(question) for question in get_questions(db, assessment.id)],
    )


def store_assessment(
    db: Session, student_id: str, payload: GenerateAssessmentRequest, generated: list[GeneratedQuestion],
) -> AssessmentResponse:
    assessment = Assessment(student_id=student_id, **payload.model_dump())
    db.add(assessment)
    db.flush()
    questions = [
        AssessmentQuestion(assessment_id=assessment.id, position=position, **question.model_dump())
        for position, question in enumerate(generated)
    ]
    db.add_all(questions)
    db.flush()
    return AssessmentResponse(
        **summarize(assessment, None).model_dump(),
        questions=[AssessmentQuestionResponse.model_validate(question) for question in questions],
    )
