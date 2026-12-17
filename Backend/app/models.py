from datetime import datetime, timezone
from sqlalchemy import CheckConstraint, Column, DateTime, Boolean, Float, ForeignKey, Index, String, UniqueConstraint
from app.core.database import Base
from uuid import uuid4
from sqlalchemy import Integer

from sqlalchemy import Text, JSON


class Student(Base):
    __tablename__ = "students"
    id = Column(String(50), primary_key=True)
    name = Column(String(120), nullable=False)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    educational_level = Column(String(120), nullable=True)
    interests = Column(JSON(none_as_null=True), nullable=True)
    learning_goals = Column(Text, nullable=True)
    preferred_difficulty = Column(String(20), nullable=True)
    daily_learning_target = Column(Integer, nullable=True)

class OAuthAccount(Base):
    __tablename__ = "oauth_accounts"
    id = Column(String(50), primary_key=True)
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(50), nullable=False)
    provider_user_id = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    __table_args__ = (
        UniqueConstraint("provider", "provider_user_id", name="uq_oauth_provider_user"),
    )

class RefreshSession(Base):
    __tablename__ = "refresh_sessions"
    id = Column(String(50), primary_key=True)
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(255), unique=True, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"
    id = Column(String(50), primary_key=True)
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = Column(String(255), unique=True, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class StudyDocument(Base):
    __tablename__ = "study_documents"

    id = Column(
        String(50),
        primary_key=True,
        default=lambda: str(uuid4())
    )

    student_id = Column(
        String(50),
        ForeignKey("students.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    filename = Column(String(255), nullable=False)

    file_type = Column(String(20), nullable=False)

    file_size = Column(Integer, nullable=False)

    file_path = Column(String(500), nullable=False)

    index_path = Column(String(500), nullable=True)

    chunk_count = Column(Integer, default=0, nullable=False)

    status = Column(
        String(20),
        default="pending",
        nullable=False
    )

    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )



class TutorConversation(Base):

    __tablename__ = "tutor_conversations"

    id = Column(
        String(50),
        primary_key=True,
        default=lambda: str(uuid4())
    )

    student_id = Column(
        String(50),
        ForeignKey("students.id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )

    title = Column(
        String(255),
        default="New Conversation",
        nullable=False
    )

    document_ids = Column(
        JSON,
        default=list,
        nullable=False
    )

    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False
    )


class TutorMessage(Base):

    __tablename__ = "tutor_messages"
    __table_args__ = (
        Index("uq_tutor_messages_conversation_position", "conversation_id", "position", unique=True),
    )

    id = Column(
        String(50),
        primary_key=True,
        default=lambda: str(uuid4())
    )

    conversation_id = Column(
        String(50),
        ForeignKey(
            "tutor_conversations.id",
            ondelete="CASCADE"
        ),
        nullable=False,
        index=True
    )

    role = Column(
        String(20),
        nullable=False
    )

    position = Column(Integer, nullable=True)

    content = Column(
        Text,
        nullable=False
    )

    sources = Column(
        JSON,
        default=list,
        nullable=False
    )

    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )


class Assessment(Base):
    __tablename__ = "assessments"

    id = Column(String(50), primary_key=True, default=lambda: str(uuid4()))
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    topic = Column(String(300), nullable=False)
    difficulty = Column(String(20), nullable=False)
    question_count = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class AssessmentQuestion(Base):
    __tablename__ = "assessment_questions"
    __table_args__ = (
        UniqueConstraint("assessment_id", "position", name="uq_assessment_question_position"),
        CheckConstraint("correct_option BETWEEN 0 AND 3", name="ck_assessment_correct_option"),
    )

    id = Column(String(50), primary_key=True, default=lambda: str(uuid4()))
    assessment_id = Column(String(50), ForeignKey("assessments.id", ondelete="CASCADE"), nullable=False)
    position = Column(Integer, nullable=False)
    question_text = Column(Text, nullable=False)
    options = Column(JSON, nullable=False)
    correct_option = Column(Integer, nullable=False)
    explanation = Column(Text, nullable=False)
    subtopic = Column(String(200), nullable=False)
    difficulty = Column(String(20), nullable=False)


class AssessmentResult(Base):
    __tablename__ = "assessment_results"

    assessment_id = Column(String(50), ForeignKey("assessments.id", ondelete="CASCADE"), primary_key=True)
    correct_count = Column(Integer, nullable=False)
    accuracy = Column(Float, nullable=False)
    subtopic_accuracy = Column(JSON, nullable=False)
    revision_recommendations = Column(JSON, nullable=False)
    submitted_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class AssessmentAnswer(Base):
    __tablename__ = "assessment_answers"
    __table_args__ = (
        CheckConstraint("selected_option BETWEEN 0 AND 3", name="ck_assessment_selected_option"),
    )

    assessment_id = Column(String(50), ForeignKey("assessment_results.assessment_id", ondelete="CASCADE"), primary_key=True)
    question_id = Column(String(50), ForeignKey("assessment_questions.id", ondelete="CASCADE"), primary_key=True)
    selected_option = Column(Integer, nullable=False)
