from datetime import date, timedelta
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.api.auth import get_current_student
from app.core.database import get_db
from app.daily_quiz_models import (
    DailyQuiz, DailyQuizChallenge, DailyQuizNotification, DailyQuizScheduleInterval, DailyQuizSubmission,
)
from app.daily_quiz_schemas import (
    ChallengeDetail, ChallengeResponse, CreateChallengeRequest, DailyQuizResponse, DailyQuizResult,
    ExtendChallengeRequest, NotificationResponse, ScheduleInterval, SubmitDailyQuizRequest,
)
from app.models import Student
from app.services.daily_quiz_service import (
    DAY, adaptive_difficulty, as_utc, challenge_response, daily_quiz, legacy_schedule, local_date, notify,
    quiz_rows, quiz_summary, recorded_intervals, result_response, student_transaction, submitted_days,
    sync_active_challenge,
)
from app.services.question_generation import QuestionGenerationError, generate_questions
from app.services.question_scoring import ScoringQuestion, score_questions

router = APIRouter(prefix="/daily-quizzes", tags=["Daily quizzes"])
Database = Annotated[Session, Depends(get_db)]
CurrentStudent = Annotated[Student, Depends(get_current_student)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0)]


def owned_challenge(db: Session, student_id: str, challenge_id: str) -> DailyQuizChallenge:
    challenge = db.scalar(select(DailyQuizChallenge).where(
        DailyQuizChallenge.id == challenge_id, DailyQuizChallenge.student_id == student_id,
    ))
    if challenge is None:
        raise HTTPException(status_code=404, detail="Challenge not found")
    return challenge


def owned_quiz(db: Session, student_id: str, quiz_id: str):
    row = db.execute(
        select(DailyQuiz, DailyQuizSubmission, DailyQuizChallenge)
        .join(DailyQuizChallenge, DailyQuizChallenge.id == DailyQuiz.challenge_id)
        .outerjoin(DailyQuizSubmission, DailyQuizSubmission.quiz_id == DailyQuiz.id)
        .where(DailyQuiz.id == quiz_id, DailyQuizChallenge.student_id == student_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Daily quiz not found")
    return row


@router.post("/challenges", response_model=ChallengeResponse, status_code=201)
def create_challenge(payload: CreateChallengeRequest, student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        if sync_active_challenge(db, student_id, now) is not None:
            raise HTTPException(status_code=409, detail="You already have an active challenge")
        today = local_date(now, payload.timezone)
        challenge = DailyQuizChallenge(
            student_id=student_id, starts_on=today,
            ends_on=today + timedelta(days=payload.duration_days - 1), **payload.model_dump(),
        )
        db.add(challenge)
        db.flush()
        db.add(DailyQuizScheduleInterval(
            challenge_id=challenge.id, starts_on=challenge.starts_on, ends_on=challenge.ends_on,
        ))
        sync_active_challenge(db, student_id, now)
        return challenge_response(db, challenge, now)


@router.get("/challenges/active", response_model=ChallengeResponse | None)
def active_challenge(student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        challenge = sync_active_challenge(db, student_id, now)
        return challenge_response(db, challenge, now) if challenge is not None else None


@router.get("/challenges", response_model=list[ChallengeResponse])
def challenge_history(student: CurrentStudent, db: Database, limit: Limit = 20, offset: Offset = 0):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        challenges = db.scalars(select(DailyQuizChallenge)
            .where(DailyQuizChallenge.student_id == student_id)
            .order_by(DailyQuizChallenge.created_at.desc(), DailyQuizChallenge.id.desc())
            .limit(limit).offset(offset))
        return [challenge_response(db, challenge, now) for challenge in challenges]


@router.get("/challenges/{challenge_id}", response_model=ChallengeDetail)
def challenge_detail(challenge_id: str, student: CurrentStudent, db: Database, limit: Limit = 20, offset: Offset = 0):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        challenge = owned_challenge(db, student_id, challenge_id)
        today = local_date(now, challenge.timezone)
        quizzes = db.execute(quiz_rows(challenge.id).order_by(DailyQuiz.quiz_date.desc()).limit(limit).offset(offset))
        intervals = [ScheduleInterval.model_validate(row) for row in recorded_intervals(db, challenge.id)]
        if not intervals:
            legacy = legacy_schedule(challenge)
            if legacy is not None:
                intervals.append(legacy)
        return ChallengeDetail(
            **challenge_response(db, challenge, now).model_dump(),
            quizzes=[quiz_summary(quiz, submission, challenge, today) for quiz, submission in quizzes],
            scheduled_intervals=intervals,
        )


@router.post("/challenges/{challenge_id}/extend", response_model=ChallengeResponse)
def extend_challenge(challenge_id: str, payload: ExtendChallengeRequest, student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        active = sync_active_challenge(db, student_id, now)
        challenge = owned_challenge(db, student_id, challenge_id)
        if challenge.status == "cancelled" or (active is not None and active.id != challenge.id):
            raise HTTPException(status_code=409, detail="This challenge cannot be extended")
        today = local_date(now, challenge.timezone)
        if not recorded_intervals(db, challenge.id):
            legacy = legacy_schedule(challenge)
            if legacy is not None:
                db.add(DailyQuizScheduleInterval(challenge_id=challenge.id, **legacy.model_dump()))
        extension_start = max(today, challenge.ends_on + DAY)
        challenge.ends_on = extension_start + timedelta(days=payload.duration_days - 1)
        db.add(DailyQuizScheduleInterval(
            challenge_id=challenge.id, starts_on=extension_start, ends_on=challenge.ends_on,
        ))
        challenge.duration_days += payload.duration_days
        challenge.status = "active"
        challenge.closed_on = None
        db.flush()
        sync_active_challenge(db, student_id, now)
        return challenge_response(db, challenge, now)


@router.post("/challenges/{challenge_id}/cancel", response_model=ChallengeResponse)
def cancel_challenge(challenge_id: str, student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        challenge = owned_challenge(db, student_id, challenge_id)
        if challenge.status != "active":
            raise HTTPException(status_code=409, detail="Only an active challenge can be cancelled")
        challenge.status = "cancelled"
        challenge.closed_on = local_date(now, challenge.timezone)
        return challenge_response(db, challenge, now)


def public_quiz(
    quiz: DailyQuiz, submission: DailyQuizSubmission | None, challenge: DailyQuizChallenge, today: date,
) -> DailyQuizResponse:
    return DailyQuizResponse(
        **quiz_summary(quiz, submission, challenge, today).model_dump(), questions=quiz.questions,
    )


@router.get("/today", response_model=DailyQuizResponse)
def get_today(student: CurrentStudent, db: Database, response: Response):
    response.headers["Cache-Control"] = "no-store"
    student_id = student.id
    with student_transaction(db, student_id) as now:
        challenge = sync_active_challenge(db, student_id, now)
        if challenge is not None:
            today = local_date(now, challenge.timezone)
            if today < challenge.starts_on:
                raise HTTPException(status_code=409, detail="The challenge has not started locally")
            existing = daily_quiz(db, challenge.id, today)
            if existing is not None:
                return public_quiz(*existing, challenge, today)
            recent_scores = [row.accuracy for row in submitted_days(db, challenge.id)[-3:]]
            difficulty = adaptive_difficulty(challenge.difficulty, recent_scores)
            recent_sets = db.scalars(select(DailyQuiz.questions)
                .where(DailyQuiz.challenge_id == challenge.id)
                .order_by(DailyQuiz.quiz_date.desc()).limit(5))
            prior_questions = [question["question_text"] for questions in recent_sets for question in questions][:30]
            challenge_id, topic, count = challenge.id, challenge.topic, challenge.questions_per_day
    if challenge is None:
        raise HTTPException(status_code=404, detail="No active challenge")

    # Generation may be slow. Recheck the local date, challenge, and winning quiz after it returns.
    try:
        generated = generate_questions(topic, difficulty, count, avoid_questions=prior_questions)
    except QuestionGenerationError:
        generated = None

    with student_transaction(db, student_id) as now:
        challenge = sync_active_challenge(db, student_id, now)
        if challenge is not None and challenge.id == challenge_id and local_date(now, challenge.timezone) == today:
            existing = daily_quiz(db, challenge.id, today)
            if existing is not None:
                return public_quiz(*existing, challenge, today)
            if generated is not None:
                quiz = DailyQuiz(
                    challenge_id=challenge.id, quiz_date=today, difficulty=difficulty,
                    questions=[{"id": str(uuid4()), **question.model_dump()} for question in generated],
                )
                db.add(quiz)
                db.flush()
                return public_quiz(quiz, None, challenge, today)
            raise HTTPException(status_code=502, detail="Could not generate a daily quiz. Please try again.")
    raise HTTPException(status_code=409, detail="The active challenge or local date changed. Please try again.")


@router.post("/quizzes/{quiz_id}/submit", response_model=DailyQuizResult)
def submit_quiz(quiz_id: str, payload: SubmitDailyQuizRequest, student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        quiz, existing, challenge = owned_quiz(db, student_id, quiz_id)
        if existing is not None:
            raise HTTPException(status_code=409, detail="Daily quiz already submitted")
        today = local_date(now, challenge.timezone)
        if challenge.status != "active" or quiz.quiz_date != today:
            raise HTTPException(status_code=409, detail="Only today's quiz in an active challenge can be submitted")

        answers = {answer.question_id: answer.selected_option for answer in payload.answers}
        if len(answers) != len(payload.answers):
            raise HTTPException(status_code=422, detail="Answer each question exactly once")
        try:
            score = score_questions(
                [ScoringQuestion(item["id"], item["correct_option"], item["subtopic"]) for item in quiz.questions],
                answers,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        submission = DailyQuizSubmission(
            quiz_id=quiz.id, answers=answers, correct_count=score.correct_count, accuracy=score.accuracy, submitted_at=now,
        )
        db.add(submission)
        db.flush()
        if len(submitted_days(db, challenge.id)) == challenge.duration_days:
            challenge.status = "completed"
            challenge.closed_on = today
            notify(db, challenge, "challenge_completed", today, "You completed your daily quiz challenge.", now)
        return result_response(quiz, submission, challenge)


@router.get("/quizzes/{quiz_id}/results", response_model=DailyQuizResult)
def quiz_results(quiz_id: str, student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        quiz, submission, challenge = owned_quiz(db, student_id, quiz_id)
        if submission is None:
            raise HTTPException(status_code=404, detail="Daily quiz results are not available")
        return result_response(quiz, submission, challenge)


def notification_response(row: DailyQuizNotification) -> NotificationResponse:
    return NotificationResponse(
        id=row.id, challenge_id=row.challenge_id, kind=row.kind, local_date=row.local_date, message=row.message,
        created_at=as_utc(row.created_at), read_at=as_utc(row.read_at),
    )


@router.get("/notifications", response_model=list[NotificationResponse])
def list_notifications(student: CurrentStudent, db: Database, limit: Limit = 20, offset: Offset = 0):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        rows = db.scalars(select(DailyQuizNotification).where(DailyQuizNotification.student_id == student_id)
            .order_by(DailyQuizNotification.created_at.desc(), DailyQuizNotification.id.desc())
            .limit(limit).offset(offset))
        return [notification_response(row) for row in rows]


@router.get("/notifications/unread-count")
def unread_notification_count(student: CurrentStudent, db: Database) -> dict[str, int]:
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        count = db.scalar(select(func.count()).select_from(DailyQuizNotification).where(
            DailyQuizNotification.student_id == student_id, DailyQuizNotification.read_at.is_(None),
        ))
        return {"unread_count": count}


@router.post("/notifications/read-all")
def mark_all_notifications_read(student: CurrentStudent, db: Database) -> dict[str, int]:
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        result = db.execute(update(DailyQuizNotification).where(
            DailyQuizNotification.student_id == student_id, DailyQuizNotification.read_at.is_(None),
        ).values(read_at=now))
        return {"marked_read": result.rowcount}


@router.post("/notifications/{notification_id}/read", response_model=NotificationResponse)
def mark_notification_read(notification_id: str, student: CurrentStudent, db: Database):
    student_id = student.id
    with student_transaction(db, student_id) as now:
        sync_active_challenge(db, student_id, now)
        row = db.scalar(select(DailyQuizNotification).where(
            DailyQuizNotification.student_id == student_id, DailyQuizNotification.id == notification_id,
        ))
        if row is None:
            raise HTTPException(status_code=404, detail="Notification not found")
        if row.read_at is None:
            row.read_at = now
        return notification_response(row)
