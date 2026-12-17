from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy import Row, select
from sqlalchemy.orm import Session

from app.daily_quiz_models import (
    DailyQuiz, DailyQuizChallenge, DailyQuizNotification, DailyQuizScheduleInterval, DailyQuizSubmission,
)
from app.daily_quiz_schemas import ChallengeResponse, CreateChallengeRequest, DailyQuizResult, DailyQuizSummary, ScheduleInterval
from app.models import Student
from app.services.question_generation import Difficulty

DAY = timedelta(days=1)
DIFFICULTIES = ("easy", "medium", "hard")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def local_date(now: datetime, timezone_name: str) -> date:
    return now.astimezone(ZoneInfo(timezone_name)).date()


@contextmanager
def student_transaction(db: Session, student_id: str) -> Iterator[datetime]:
    # Authentication already read the student in this session. Acquire the lock in a fresh transaction.
    db.rollback()
    with db.begin():
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        else:
            db.execute(select(Student.id).where(Student.id == student_id).with_for_update()).one()
        yield utc_now()


def quiz_rows(challenge_id: str):
    return (
        select(DailyQuiz, DailyQuizSubmission)
        .outerjoin(DailyQuizSubmission)
        .where(DailyQuiz.challenge_id == challenge_id)
    )


def daily_quiz(db: Session, challenge_id: str, day: date):
    return db.execute(quiz_rows(challenge_id).where(DailyQuiz.quiz_date == day)).one_or_none()


def recorded_intervals(db: Session, challenge_id: str):
    return db.scalars(select(DailyQuizScheduleInterval)
        .where(DailyQuizScheduleInterval.challenge_id == challenge_id)
        .order_by(DailyQuizScheduleInterval.starts_on)).all()


def legacy_schedule(challenge: DailyQuizChallenge) -> ScheduleInterval | None:
    if (challenge.ends_on - challenge.starts_on).days + 1 == challenge.duration_days:
        return ScheduleInterval(starts_on=challenge.starts_on, ends_on=challenge.ends_on)
    return None


def notify(db: Session, challenge: DailyQuizChallenge, kind: str, day: date, message: str, now: datetime):
    existing = db.scalar(select(DailyQuizNotification.id).where(
        DailyQuizNotification.challenge_id == challenge.id,
        DailyQuizNotification.kind == kind,
        DailyQuizNotification.local_date == day,
    ))
    if existing is None:
        db.add(DailyQuizNotification(
            student_id=challenge.student_id, challenge_id=challenge.id,
            kind=kind, local_date=day, message=message, created_at=now,
        ))


def sync_active_challenge(db: Session, student_id: str, now: datetime) -> DailyQuizChallenge | None:
    challenge = db.scalar(select(DailyQuizChallenge).where(
        DailyQuizChallenge.student_id == student_id, DailyQuizChallenge.status == "active",
    ))
    if challenge is None:
        return None

    today = local_date(now, challenge.timezone)
    days_left = (challenge.ends_on - today).days + 1
    if days_left <= 0:
        challenge.status = "expired"
        challenge.closed_on = challenge.ends_on + DAY
        notify(db, challenge, "challenge_expired", challenge.closed_on, "Your daily quiz challenge has expired.", now)
        db.flush()
        return None

    if today >= challenge.starts_on:
        row = daily_quiz(db, challenge.id, today)
        if row is None or row[1] is None:
            notify(db, challenge, "quiz_available", today, "Today's daily quiz is available.", now)
        if days_left == 2:
            notify(db, challenge, "two_days_remaining", today, "Two days remain in your daily quiz challenge.", now)
        if days_left == 1:
            notify(db, challenge, "final_day", today, "Today is the final day of your daily quiz challenge.", now)
    db.flush()
    return challenge


class ActiveChallengeConflict(ValueError):
    pass


def store_challenge(
    db: Session, student_id: str, payload: CreateChallengeRequest, now: datetime,
) -> ChallengeResponse:
    """Create a challenge within the caller's student transaction."""
    if sync_active_challenge(db, student_id, now) is not None:
        raise ActiveChallengeConflict("You already have an active challenge")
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


def submitted_days(db: Session, challenge_id: str):
    return db.execute(
        select(DailyQuiz.quiz_date, DailyQuizSubmission.correct_count, DailyQuizSubmission.accuracy)
        .join(DailyQuizSubmission)
        .where(DailyQuiz.challenge_id == challenge_id)
        .order_by(DailyQuiz.quiz_date)
    ).all()


def adaptive_difficulty(base: Difficulty, recent_accuracy: list[float]) -> Difficulty:
    if not recent_accuracy:
        return base
    average = sum(recent_accuracy) / len(recent_accuracy)
    step = 1 if average >= 80 else -1 if average < 50 else 0
    return cast(Difficulty, DIFFICULTIES[max(0, min(2, DIFFICULTIES.index(base) + step))])


def streaks(days: list[date], anchor: date, *, grace: bool) -> tuple[int, int]:
    used = set(days)
    if grace and anchor not in used:
        anchor -= DAY
    current = 0
    while anchor in used:
        current += 1
        anchor -= DAY
    longest = run = 0
    previous = None
    for day in sorted(used):
        run = run + 1 if previous == day - DAY else 1
        longest = max(longest, run)
        previous = day
    return current, longest


def challenge_response(db: Session, challenge: DailyQuizChallenge, now: datetime) -> ChallengeResponse:
    return challenge_progress(challenge, now, submitted_days(db, challenge.id))


def challenge_progress(challenge: DailyQuizChallenge, now: datetime, days: Sequence[Row]) -> ChallengeResponse:
    completed = len(days)
    today = local_date(now, challenge.timezone)
    anchor = challenge.ends_on if challenge.status == "expired" else challenge.closed_on or today
    current, longest = streaks(
        [row.quiz_date for row in days], anchor, grace=challenge.status in ("active", "cancelled"),
    )
    return ChallengeResponse(
        id=challenge.id, topic=challenge.topic, difficulty=challenge.difficulty,
        questions_per_day=challenge.questions_per_day, duration_days=challenge.duration_days,
        timezone=challenge.timezone, status=challenge.status, starts_on=challenge.starts_on,
        ends_on=challenge.ends_on, closed_on=challenge.closed_on, completed_days=completed,
        remaining_days=max(0, (challenge.ends_on - today).days + 1) if challenge.status == "active" else 0,
        progress_percent=round(100 * completed / challenge.duration_days, 2),
        accuracy=round(100 * sum(row.correct_count for row in days) / (completed * challenge.questions_per_day), 2)
        if completed else None,
        current_streak=current, longest_streak=longest,
    )


def quiz_summary(
    quiz: DailyQuiz, submission: DailyQuizSubmission | None, challenge: DailyQuizChallenge, today: date,
) -> DailyQuizSummary:
    status = "pending"
    if submission is not None:
        status = "submitted"
    elif challenge.status == "cancelled" and quiz.quiz_date == challenge.closed_on:
        status = "closed"
    elif quiz.quiz_date < today:
        status = "missed"
    return DailyQuizSummary(
        id=quiz.id, challenge_id=quiz.challenge_id, quiz_date=quiz.quiz_date, difficulty=quiz.difficulty,
        question_count=len(quiz.questions), status=status,
        submitted_at=as_utc(submission.submitted_at) if submission is not None else None,
        correct_count=submission.correct_count if submission is not None else None,
        accuracy=submission.accuracy if submission is not None else None,
    )


def result_response(
    quiz: DailyQuiz, submission: DailyQuizSubmission, challenge: DailyQuizChallenge,
) -> DailyQuizResult:
    return DailyQuizResult(
        **quiz_summary(quiz, submission, challenge, quiz.quiz_date).model_dump(),
        questions=[
            {
                **question,
                "selected_option": submission.answers[question["id"]],
                "is_correct": submission.answers[question["id"]] == question["correct_option"],
            }
            for question in quiz.questions
        ],
    )
