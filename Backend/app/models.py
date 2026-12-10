from datetime import datetime, timezone
from sqlalchemy import Column, String, DateTime, Boolean, ForeignKey, UniqueConstraint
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