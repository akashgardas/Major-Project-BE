from app.services.conversation_service import (
    get_recent_messages
)


def get_conversation_context(
    db,
    student_id: str,
    conversation_id: str,
    limit: int = 10
):

    messages = get_recent_messages(
        db=db,
        student_id=student_id,
        conversation_id=conversation_id,
        limit=limit
    )

    history = []

    for message in messages:

        history.append({
            "role": message.role,
            "content": message.content[:2000]
        })

    return history