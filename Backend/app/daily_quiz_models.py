from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Index, Integer, JSON, String, UniqueConstraint, text

from app.core.database import Base


class DailyQuizChallenge(Base):
    __tablename__ = "daily_quiz_challenges"
    __table_args__ = (
        CheckConstraint("status IN ('active','completed','expired','cancelled')", name="ck_daily_challenge_status"),
        Index(
            "uq_daily_challenges_active_student", "student_id", unique=True,
            postgresql_where=text("status = 'active'"), sqlite_where=text("status = 'active'"),
        ),
    )

    id = Column(String(50), primary_key=True, default=lambda: str(uuid4()))
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    topic = Column(String(300), nullable=False)
    difficulty = Column(String(20), nullable=False)
    questions_per_day = Column(Integer, nullable=False)
    duration_days = Column(Integer, nullable=False)
    timezone = Column(String(64), nullable=False)
    starts_on = Column(Date, nullable=False)
    ends_on = Column(Date, nullable=False)
    closed_on = Column(Date, nullable=True)
    status = Column(String(20), nullable=False, default="active")
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class DailyQuizScheduleInterval(Base):
    __tablename__ = "daily_quiz_schedule_intervals"
    __table_args__ = (CheckConstraint("ends_on >= starts_on", name="ck_daily_schedule_dates"),)

    challenge_id = Column(String(50), ForeignKey("daily_quiz_challenges.id", ondelete="CASCADE"), primary_key=True)
    starts_on = Column(Date, primary_key=True)
    ends_on = Column(Date, nullable=False)


class DailyQuiz(Base):
    __tablename__ = "daily_quizzes"
    __table_args__ = (UniqueConstraint("challenge_id", "quiz_date", name="uq_daily_quiz_challenge_date"),)

    id = Column(String(50), primary_key=True, default=lambda: str(uuid4()))
    challenge_id = Column(String(50), ForeignKey("daily_quiz_challenges.id", ondelete="CASCADE"), nullable=False)
    quiz_date = Column(Date, nullable=False)
    difficulty = Column(String(20), nullable=False)
    questions = Column(JSON, nullable=False)


class DailyQuizSubmission(Base):
    __tablename__ = "daily_quiz_submissions"

    quiz_id = Column(String(50), ForeignKey("daily_quizzes.id", ondelete="CASCADE"), primary_key=True)
    answers = Column(JSON, nullable=False)
    correct_count = Column(Integer, nullable=False)
    accuracy = Column(Float, nullable=False)
    submitted_at = Column(DateTime(timezone=True), nullable=False)


class DailyQuizNotification(Base):
    __tablename__ = "daily_quiz_notifications"
    __table_args__ = (
        UniqueConstraint("challenge_id", "kind", "local_date", name="uq_daily_notification_event"),
    )

    id = Column(String(50), primary_key=True, default=lambda: str(uuid4()))
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    challenge_id = Column(String(50), ForeignKey("daily_quiz_challenges.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(32), nullable=False)
    local_date = Column(Date, nullable=False)
    message = Column(String(400), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    read_at = Column(DateTime(timezone=True), nullable=True)
