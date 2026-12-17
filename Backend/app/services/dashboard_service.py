from collections.abc import Iterable

from sqlalchemy import String, cast, func, literal, null, select, union_all
from sqlalchemy.orm import Session

from app.assessment_schemas import SubtopicAccuracyResponse
from app.daily_quiz_models import DailyQuiz, DailyQuizChallenge, DailyQuizSubmission
from app.dashboard_schemas import DashboardSummary, TodayDailyQuiz
from app.models import Assessment, AssessmentResult, StudyDocument, TutorConversation
from app.services.daily_quiz_service import challenge_progress, local_date, streaks, utc_now
from app.services.question_generation import normalize_text


def submitted_assessments(student_id: str, *columns):
    return (
        select(*columns).select_from(Assessment)
        .join(AssessmentResult)
        .where(Assessment.student_id == student_id)
    )


def owned_daily_quizzes(student_id: str, *columns):
    return (
        select(*columns).select_from(DailyQuizChallenge)
        .join(DailyQuiz)
        .where(DailyQuizChallenge.student_id == student_id)
    )


def dashboard_summary(db: Session, student_id: str) -> DashboardSummary:
    now = utc_now()
    documents = (
        select(func.count()).select_from(StudyDocument)
        .where(StudyDocument.student_id == student_id).scalar_subquery()
    )
    conversations = (
        select(func.count()).select_from(TutorConversation)
        .where(TutorConversation.student_id == student_id).scalar_subquery()
    )
    assessment_count, average, document_count, conversation_count = db.execute(submitted_assessments(
        student_id, func.count(), func.avg(AssessmentResult.accuracy), documents, conversations,
    )).one()

    challenge = db.scalar(
        select(DailyQuizChallenge)
        .where(DailyQuizChallenge.student_id == student_id)
        .order_by(
            (DailyQuizChallenge.status == "active").desc(),
            DailyQuizChallenge.created_at.desc(), DailyQuizChallenge.id.desc(),
        )
        .limit(1)
    )
    submissions = db.execute(owned_daily_quizzes(
        student_id, DailyQuiz.id, DailyQuiz.challenge_id, DailyQuiz.quiz_date, DailyQuizSubmission.correct_count,
        DailyQuizChallenge.questions_per_day,
    ).join(DailyQuizSubmission)).all() if challenge is not None else []
    current = longest = 0
    active_challenge = today_quiz = None
    if challenge is not None:
        today = local_date(now, challenge.timezone)
        current, longest = streaks([row.quiz_date for row in submissions], today, grace=True)
        days = [row for row in submissions if row.challenge_id == challenge.id]
        submitted_today = next((row for row in days if row.quiz_date == today), None)
        if challenge.status == "active" and challenge.starts_on <= today <= challenge.ends_on:
            active_challenge = challenge_progress(challenge, now, days)
        if active_challenge is not None or submitted_today is not None:
            quiz_id = submitted_today.id if submitted_today is not None else db.scalar(
                owned_daily_quizzes(student_id, DailyQuiz.id)
                .where(DailyQuiz.challenge_id == challenge.id, DailyQuiz.quiz_date == today)
            )
            today_quiz = TodayDailyQuiz(
                challenge_id=challenge.id, quiz_id=quiz_id, quiz_date=today, completed=submitted_today is not None,
            )

    total_questions = sum(row.questions_per_day for row in submissions)
    return DashboardSummary(
        completed_assessments=assessment_count,
        average_assessment_percentage=round(average, 2) if average is not None else None,
        completed_daily_quizzes=len(submissions),
        current_daily_quiz_streak=current,
        longest_daily_quiz_streak=longest,
        daily_quiz_accuracy=(
            round(100 * sum(row.correct_count for row in submissions) / total_questions, 2)
            if total_questions else None
        ),
        active_challenge=active_challenge,
        today_daily_quiz=today_quiz,
        uploaded_documents=document_count,
        tutor_conversations=conversation_count,
    )


def recent_activity(db: Session, student_id: str, limit: int):
    def fields(kind, resource_id, title, timestamp, challenge_id=None):
        return (
            literal(kind).label("type"), resource_id.label("id"), title.label("title"),
            timestamp.label("occurred_at"),
            (challenge_id if challenge_id is not None else cast(null(), String(50))).label("challenge_id"),
        )

    activity = union_all(
        submitted_assessments(student_id, *fields(
            "assessment_completed", Assessment.id, Assessment.topic, AssessmentResult.submitted_at,
        )),
        owned_daily_quizzes(student_id, *fields(
            "daily_quiz_completed", DailyQuiz.id, DailyQuizChallenge.topic,
            DailyQuizSubmission.submitted_at, DailyQuiz.challenge_id,
        )).join(DailyQuizSubmission),
        select(*fields(
            "document_uploaded", StudyDocument.id, StudyDocument.filename, StudyDocument.created_at,
        )).where(StudyDocument.student_id == student_id),
        select(*fields(
            "tutor_conversation", TutorConversation.id, TutorConversation.title, TutorConversation.updated_at,
        )).where(TutorConversation.student_id == student_id),
    ).subquery()
    return db.execute(
        select(activity).order_by(activity.c.occurred_at.desc(), activity.c.type, activity.c.id).limit(limit)
    ).mappings().all()


def weak_subtopics(db: Session, student_id: str, limit: int) -> list[SubtopicAccuracyResponse]:
    rows = submitted_assessments(student_id, AssessmentResult.subtopic_accuracy)
    return summarize_weak_subtopics(db.scalars(rows).yield_per(100), limit)


def summarize_weak_subtopics(
    score_sets: Iterable[list[dict]], limit: int,
) -> list[SubtopicAccuracyResponse]:
    counts: dict[str, tuple[str, int, int]] = {}
    for scores in score_sets:
        for score in scores:
            name = score["subtopic"]
            key = normalize_text(name)
            label, correct, total = counts.get(key, (name, 0, 0))
            counts[key] = (min(label, name), correct + score["correct_count"], total + score["question_count"])

    weakest = sorted(
        ((key, label, correct, total) for key, (label, correct, total) in counts.items() if correct < total),
        key=lambda row: (row[2] / row[3], row[0]),
    )[:limit]
    return [
        SubtopicAccuracyResponse(subtopic=label, correct_count=correct, question_count=total,
                                 accuracy=round(100 * correct / total, 2))
        for _, label, correct, total in weakest
    ]


def assessment_performance(db: Session, student_id: str, limit: int):
    history = submitted_assessments(
        student_id, Assessment.id, Assessment.topic, Assessment.difficulty, Assessment.question_count,
        AssessmentResult.correct_count, AssessmentResult.accuracy, AssessmentResult.submitted_at,
    ).order_by(AssessmentResult.submitted_at.desc(), Assessment.id).limit(limit)
    return {"assessments": db.execute(history).mappings().all(), "weak_subtopics": weak_subtopics(db, student_id, limit)}
