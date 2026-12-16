from sqlalchemy import (
    JSON, Boolean, CheckConstraint, Column, DateTime, ForeignKey, ForeignKeyConstraint,
    Index, Integer, String, UniqueConstraint,
)

from app.core.database import Base


class LearningCourse(Base):
    __tablename__ = "learning_courses"
    __table_args__ = (
        UniqueConstraint("student_id", "idempotency_key"),
        CheckConstraint("status IN ('generating', 'active', 'archived')"),
        Index("ix_learning_courses_owner_created", "student_id", "created_at", "id"),
    )

    id = Column(String(36), primary_key=True)
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False)
    title = Column(String(160), nullable=False)
    subject = Column(String(160), nullable=False)
    current_knowledge_level = Column(String(120), nullable=False)
    target_knowledge_level = Column(String(120), nullable=False)
    learning_objective = Column(String(600), nullable=False)
    duration_days = Column(Integer)
    daily_study_minutes = Column(Integer)
    status = Column(String(12), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    request_hash = Column(String(64), nullable=False)
    generation_token = Column(String(36))
    generation_until = Column(DateTime(timezone=True))


class CourseTopic(Base):
    __tablename__ = "course_topics"
    __table_args__ = (
        ForeignKeyConstraint(
            ["course_id", "parent_id"], ["course_topics.course_id", "course_topics.id"],
        ),
        UniqueConstraint("course_id", "order"),
        CheckConstraint("kind IN ('stage', 'group', 'topic')"),
    )

    course_id = Column(String(36), ForeignKey("learning_courses.id", ondelete="CASCADE"), primary_key=True)
    id = Column(String(40), primary_key=True)
    parent_id = Column(String(40))
    title = Column(String(160), nullable=False)
    description = Column(String(600), nullable=False)
    kind = Column(String(5), nullable=False)
    learning_objectives = Column(JSON, nullable=False)
    required = Column(Boolean, nullable=False)
    order = Column(Integer, nullable=False)
    is_entry = Column(Boolean, nullable=False)


class TopicPrerequisite(Base):
    __tablename__ = "course_topic_prerequisites"
    __table_args__ = (
        ForeignKeyConstraint(
            ["course_id", "topic_id"], ["course_topics.course_id", "course_topics.id"], ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["course_id", "prerequisite_id"], ["course_topics.course_id", "course_topics.id"], ondelete="CASCADE",
        ),
        CheckConstraint("topic_id <> prerequisite_id"),
    )

    course_id = Column(String(36), primary_key=True)
    topic_id = Column(String(40), primary_key=True)
    prerequisite_id = Column(String(40), primary_key=True)


class TopicProgress(Base):
    __tablename__ = "course_topic_progress"
    __table_args__ = (
        ForeignKeyConstraint(
            ["course_id", "topic_id"], ["course_topics.course_id", "course_topics.id"], ondelete="CASCADE",
        ),
        CheckConstraint("status IN ('not_started', 'in_progress', 'completed')"),
    )

    course_id = Column(String(36), primary_key=True)
    topic_id = Column(String(40), primary_key=True)
    status = Column(String(12), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
