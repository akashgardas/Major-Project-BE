from collections.abc import Sequence
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import get_current_student
from app.assessment_schemas import (
    AssessmentQuestionResponse,
    AssessmentResponse,
    AssessmentResultResponse,
    AssessmentSummary,
    GenerateAssessmentRequest,
    GradedQuestionResponse,
    SubmitAssessmentRequest,
)
from app.core.database import get_db
from app.models import Assessment, AssessmentAnswer, AssessmentQuestion, AssessmentResult, Student
from app.services.question_generation import QuestionGenerationError, generate_questions
from app.services.question_scoring import ScoringQuestion, score_questions

router = APIRouter(prefix="/assessments", tags=["Assessments"])
Database = Annotated[Session, Depends(get_db)]
CurrentStudent = Annotated[Student, Depends(get_current_student)]


def owned_assessments(student_id: str):
    return (
        select(Assessment, AssessmentResult)
        .outerjoin(AssessmentResult, AssessmentResult.assessment_id == Assessment.id)
        .where(Assessment.student_id == student_id)
    )


def get_owned_assessment(db: Session, student_id: str, assessment_id: str):
    row = db.execute(owned_assessments(student_id).where(Assessment.id == assessment_id)).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Assessment not found")
    return row


def get_questions(db: Session, assessment_id: str):
    return db.scalars(
        select(AssessmentQuestion)
        .where(AssessmentQuestion.assessment_id == assessment_id)
        .order_by(AssessmentQuestion.position)
    ).all()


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


def result_response(
    assessment: Assessment,
    result: AssessmentResult,
    questions: Sequence[AssessmentQuestion],
    answers: dict[str, int],
) -> AssessmentResultResponse:
    return AssessmentResultResponse(
        **summarize(assessment, result).model_dump(),
        questions=[
            GradedQuestionResponse(
                **AssessmentQuestionResponse.model_validate(question).model_dump(),
                selected_option=answers[question.id],
                correct_option=question.correct_option,
                explanation=question.explanation,
                is_correct=answers[question.id] == question.correct_option,
            )
            for question in questions
        ],
        subtopic_accuracy=result.subtopic_accuracy,
        revision_recommendations=result.revision_recommendations,
    )


@router.post("/generate", response_model=AssessmentResponse, status_code=201)
def generate_assessment(payload: GenerateAssessmentRequest, student: CurrentStudent, db: Database):
    student_id = student.id
    # Release the connection used by JWT authentication before waiting for Gemini.
    db.rollback()
    try:
        generated = generate_questions(payload.topic, payload.difficulty, payload.question_count)
    except QuestionGenerationError:
        raise HTTPException(status_code=502, detail="Could not generate an assessment. Please try again.") from None

    assessment = Assessment(student_id=student_id, **payload.model_dump())
    db.add(assessment)
    db.flush()
    questions = [
        AssessmentQuestion(assessment_id=assessment.id, position=position, **question.model_dump())
        for position, question in enumerate(generated)
    ]
    db.add_all(questions)
    db.flush()
    response = AssessmentResponse(
        **summarize(assessment, None).model_dump(),
        questions=[AssessmentQuestionResponse.model_validate(question) for question in questions],
    )
    db.commit()
    return response


@router.get("", response_model=list[AssessmentSummary])
def list_assessments(
    student: CurrentStudent,
    db: Database,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    rows = db.execute(
        owned_assessments(student.id)
        .order_by(Assessment.created_at.desc(), Assessment.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [summarize(assessment, result) for assessment, result in rows]


@router.get("/{assessment_id}", response_model=AssessmentResponse)
def retrieve_assessment(assessment_id: str, student: CurrentStudent, db: Database):
    assessment, result = get_owned_assessment(db, student.id, assessment_id)
    return AssessmentResponse(
        **summarize(assessment, result).model_dump(),
        questions=[AssessmentQuestionResponse.model_validate(question) for question in get_questions(db, assessment.id)],
    )


@router.post("/{assessment_id}/submit", response_model=AssessmentResultResponse)
def submit_assessment(assessment_id: str, payload: SubmitAssessmentRequest, student: CurrentStudent, db: Database):
    assessment, existing_result = get_owned_assessment(db, student.id, assessment_id)
    if existing_result is not None:
        raise HTTPException(status_code=409, detail="Assessment already submitted")

    questions = get_questions(db, assessment.id)
    answers = {answer.question_id: answer.selected_option for answer in payload.answers}
    if len(answers) != len(payload.answers):
        raise HTTPException(status_code=422, detail="Answer each question exactly once")
    try:
        score = score_questions(
            [ScoringQuestion(question.id, question.correct_option, question.subtopic) for question in questions],
            answers,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    result = AssessmentResult(
        assessment_id=assessment.id,
        correct_count=score.correct_count,
        accuracy=score.accuracy,
        subtopic_accuracy=[asdict(subtopic) for subtopic in score.subtopic_accuracy],
        revision_recommendations=score.revision_recommendations,
    )
    db.add(result)
    # The result primary key allows only one submission, including concurrent requests.
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if db.get(AssessmentResult, assessment_id) is not None:
            raise HTTPException(status_code=409, detail="Assessment already submitted") from None
        raise
    db.add_all([
        AssessmentAnswer(assessment_id=assessment.id, question_id=question_id, selected_option=selected_option)
        for question_id, selected_option in answers.items()
    ])
    response = result_response(assessment, result, questions, answers)
    db.commit()
    return response


@router.get("/{assessment_id}/results", response_model=AssessmentResultResponse)
def retrieve_results(assessment_id: str, student: CurrentStudent, db: Database):
    assessment, result = get_owned_assessment(db, student.id, assessment_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Assessment results are not available")
    answers = dict(db.execute(
        select(AssessmentAnswer.question_id, AssessmentAnswer.selected_option)
        .where(AssessmentAnswer.assessment_id == assessment.id)
    ).all())
    return result_response(assessment, result, get_questions(db, assessment.id), answers)
