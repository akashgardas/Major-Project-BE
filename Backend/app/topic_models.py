from sqlalchemy import Column, DateTime, ForeignKey, ForeignKeyConstraint, JSON, String

from app.core.database import Base


def topic_fk():
    return ForeignKeyConstraint(
        ["course_id", "topic_id"], ["course_topics.course_id", "course_topics.id"], ondelete="CASCADE",
    )


class TopicLesson(Base):
    __tablename__ = "course_topic_lessons"
    __table_args__ = (topic_fk(),)

    course_id = Column(String(36), primary_key=True)
    topic_id = Column(String(40), primary_key=True)
    content = Column(JSON(none_as_null=True))
    generated_at = Column(DateTime(timezone=True))
    generation_token = Column(String(36))
    generation_until = Column(DateTime(timezone=True))


class TopicAssessment(Base):
    __tablename__ = "course_topic_assessments"
    __table_args__ = (topic_fk(),)

    course_id = Column(String(36), primary_key=True)
    topic_id = Column(String(40), primary_key=True)
    request_key = Column(String(128), primary_key=True)
    request_hash = Column(String(64), nullable=False)
    assessment_id = Column(String(50), ForeignKey("assessments.id", ondelete="CASCADE"), unique=True)
    generation_token = Column(String(36))
    generation_until = Column(DateTime(timezone=True))


class TopicChallenge(Base):
    __tablename__ = "course_topic_challenges"
    __table_args__ = (topic_fk(),)

    course_id = Column(String(36), primary_key=True)
    topic_id = Column(String(40), primary_key=True)
    request_key = Column(String(128), primary_key=True)
    request_hash = Column(String(64), nullable=False)
    challenge_id = Column(String(50), ForeignKey("daily_quiz_challenges.id", ondelete="CASCADE"),
                          nullable=False, unique=True)


class TopicConversation(Base):
    __tablename__ = "course_topic_conversations"
    __table_args__ = (topic_fk(),)

    course_id = Column(String(36), primary_key=True)
    topic_id = Column(String(40), primary_key=True)
    document_hash = Column(String(64), primary_key=True)
    conversation_id = Column(String(50), ForeignKey("tutor_conversations.id", ondelete="CASCADE"),
                             nullable=False, unique=True)
