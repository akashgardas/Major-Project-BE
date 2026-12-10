from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import TutorConversation, TutorMessage

from app.services.document_service import get_document


def create_conversation(
    db: Session,
    student_id: str,
    document_ids: list[str],
    title: str = "New Conversation"
):

    document_ids = list(dict.fromkeys(document_ids))

    if not 1 <= len(document_ids) <= 5:
        raise ValueError("Select between 1 and 5 documents.")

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
    db.commit()
    db.refresh(conversation)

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

    conversation = get_conversation(
        db,
        student_id,
        conversation_id
    )

    user_message = TutorMessage(
        conversation_id=conversation_id,
        role="user",
        content=question,
        sources=[],
        created_at=datetime.now(timezone.utc)
    )

    db.add(user_message)
    db.flush()

    assistant_message = TutorMessage(
        conversation_id=conversation_id,
        role="assistant",
        content=answer,
        sources=sources,
        created_at=datetime.now(timezone.utc)
    )

    # Generate initial conversation title
    if conversation.title == "New Conversation":
        conversation.title = question[:60]

    conversation.updated_at = datetime.now(timezone.utc)

    try:
        db.add_all([
            user_message,
            assistant_message
        ])

        db.commit()

    except Exception:
        db.rollback()
        raise

    return user_message, assistant_message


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
        .order_by(
            TutorMessage.created_at.asc(),
            TutorMessage.id.asc()
        )
        .all()
    )


def get_recent_messages(
    db: Session,
    student_id: str,
    conversation_id: str,
    limit: int = 10
):

    get_conversation(
        db,
        student_id,
        conversation_id
    )

    messages = (
        db.query(TutorMessage)
        .filter(
            TutorMessage.conversation_id == conversation_id
        )
        .order_by(
            TutorMessage.created_at.desc(),
            TutorMessage.id.desc()
        )
        .limit(limit)
        .all()
    )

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
        db.delete(conversation)
        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "message": "Conversation deleted successfully.",
        "conversation_id": conversation_id
    }