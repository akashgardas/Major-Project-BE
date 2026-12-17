from datetime import datetime, timezone

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.orm import Session

from app.models import TutorConversation, TutorMessage

from app.services.document_service import get_document
from app.topic_models import TopicConversation


def create_conversation(
    db: Session,
    student_id: str,
    document_ids: list[str],
    title: str = "New Conversation", *, commit: bool = True,
):

    document_ids = list(dict.fromkeys(document_ids))

    if len(document_ids) > 5:
        raise ValueError("Select up to 5 documents.")

    # Verify ownership and availability
    for document_id in document_ids:

        document = get_document(
            db,
            student_id,
            document_id
        )

        if document.status != "ready":
            raise ValueError("Selected document is not ready.")

    conversation = TutorConversation(
        student_id=student_id,
        title=title.strip()[:255] or "New Conversation",
        document_ids=document_ids
    )

    db.add(conversation)
    if commit:
        db.commit()
        db.refresh(conversation)
    else:
        db.flush()

    return conversation


def get_conversation(
    db: Session,
    student_id: str,
    conversation_id: str
):

    conversation = (
        db.query(TutorConversation)
        .filter(
            TutorConversation.id == conversation_id,
            TutorConversation.student_id == student_id
        )
        .first()
    )

    if conversation is None:
        raise LookupError("Conversation not found.")

    return conversation


def get_student_conversations(
    db: Session,
    student_id: str
):

    return (
        db.query(TutorConversation)
        .filter(
            TutorConversation.student_id == student_id
        )
        .order_by(
            TutorConversation.updated_at.desc()
        )
        .all()
    )


def save_chat_exchange(
    db: Session,
    student_id: str,
    conversation_id: str,
    question: str,
    answer: str,
    sources: list[dict]
):
    now = datetime.now(timezone.utc)
    try:
        # Acquire the write lock before reading the last position so concurrent
        # exchanges cannot interleave. The update also checks conversation ownership.
        updated = db.execute(
            update(TutorConversation)
            .where(TutorConversation.id == conversation_id, TutorConversation.student_id == student_id)
            .values(
                title=case((TutorConversation.title == "New Conversation", question[:60]),
                           else_=TutorConversation.title),
                updated_at=case((TutorConversation.updated_at < now, now), else_=TutorConversation.updated_at),
            )
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            raise LookupError("Conversation not found.")
        last_position = db.scalar(
            select(func.max(TutorMessage.position)).where(TutorMessage.conversation_id == conversation_id)
        ) or 0
        user_message = TutorMessage(
            conversation_id=conversation_id, role="user", content=question, sources=[],
            created_at=now, position=last_position + 1,
        )
        assistant_message = TutorMessage(
            conversation_id=conversation_id, role="assistant", content=answer, sources=sources,
            created_at=now, position=last_position + 2,
        )
        db.add_all([user_message, assistant_message])
        db.commit()
    except Exception:
        db.rollback()
        raise

    return user_message, assistant_message


def _message_order(*, newest_first: bool = False):
    # Legacy rows predate positioned exchanges. A role tie-break keeps a tied
    # legacy prompt ahead of its reply when only one pair shares a timestamp.
    legacy_role = case((TutorMessage.role == "user", 0), (TutorMessage.role == "assistant", 1), else_=2)
    if newest_first:
        return (TutorMessage.position.desc().nulls_last(), TutorMessage.created_at.desc(),
                legacy_role.desc(), TutorMessage.id.desc())
    return (TutorMessage.position.asc().nulls_first(), TutorMessage.created_at.asc(),
            legacy_role.asc(), TutorMessage.id.asc())


def get_conversation_messages(
    db: Session,
    student_id: str,
    conversation_id: str
):

    get_conversation(
        db,
        student_id,
        conversation_id
    )

    return (
        db.query(TutorMessage)
        .filter(
            TutorMessage.conversation_id == conversation_id
        )
        .order_by(*_message_order())
        .all()
    )


def get_recent_messages(
    db: Session,
    student_id: str,
    conversation_id: str,
    limit: int = 10
):

    messages = (
        db.query(TutorMessage)
        .join(TutorConversation, TutorConversation.id == TutorMessage.conversation_id)
        .filter(
            TutorMessage.conversation_id == conversation_id,
            TutorConversation.student_id == student_id,
        )
        .order_by(*_message_order(newest_first=True))
        .limit(limit)
        .all()
    )

    if not messages:
        get_conversation(db, student_id, conversation_id)
    return list(reversed(messages))


def delete_conversation(
    db: Session,
    student_id: str,
    conversation_id: str
):

    conversation = get_conversation(
        db,
        student_id,
        conversation_id
    )

    try:
        db.execute(delete(TopicConversation).where(TopicConversation.conversation_id == conversation_id))
        db.delete(conversation)
        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "message": "Conversation deleted successfully.",
        "conversation_id": conversation_id
    }
