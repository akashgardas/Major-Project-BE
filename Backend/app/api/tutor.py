import logging

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File
)

from typing import Annotated
from pydantic import WithJsonSchema

from sqlalchemy.orm import Session

from app.core.database import get_db
from app.api.auth import get_current_student
from app.models import Student

from app.schemas import (
    StudyDocumentResponse,
    DocumentUploadResponse
)

from app.services.document_service import (
    process_document,
    get_student_documents,
    get_document,
    MAX_FILE_SIZE
)

from app.schemas import (
    TutorChatRequest,
    TutorChatResponse
)

from app.services.document_service import (
    get_document_retriever
)

from app.services.rag_service import answer_question
from app.services.tutor_generation import explain_question
from app.orchestration.router import RoutingError
from app.orchestration.convergence import ConvergenceError
from app.orchestration.student_context import RagContext
from app.orchestration.student_state import StudentState

from app.services.document_service import (
    get_multiple_document_retriever
)

from uuid import UUID
from app.services.document_service import delete_document

from app.schemas import (
    ConversationCreateRequest,
    ConversationResponse,
    TutorMessageResponse
)

from app.services.conversation_service import (
    create_conversation,
    get_conversation,
    get_student_conversations,
    get_conversation_messages,
    save_chat_exchange,
    delete_conversation
)




BinaryUploadFile = Annotated[
    UploadFile,
    WithJsonSchema({
        "type": "string",
        "format": "binary"
    })
]


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/tutor",
    tags=["AI Tutor"]
)

MAX_FILES = 5


@router.post(
    "/documents/upload",
    response_model=DocumentUploadResponse
)
def upload_documents(
    files: list[BinaryUploadFile] = File(...),
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    if len(files) > MAX_FILES:
        raise HTTPException(
            status_code=400,
            detail="Maximum 5 files per upload."
        )

    documents = []
    errors = []

    for file in files:

        filename = file.filename or "unknown"

        try:

            content = file.file.read(MAX_FILE_SIZE + 1)

            if len(content) > MAX_FILE_SIZE:
                raise ValueError("File exceeds 20 MB limit.")

            document = process_document(
                db=db,
                student_id=current_student.id,
                filename=filename,
                file_content=content
            )

            documents.append(
                StudyDocumentResponse.model_validate(document)
            )

        except ValueError as exc:

            errors.append({
                "filename": filename,
                "error": str(exc)
            })

        except Exception as exc:

            db.rollback()
            logger.error("Document processing failed (%s)", type(exc).__name__)

            errors.append({
                "filename": filename,
                "error": "Document processing failed."
            })

        finally:
            file.file.close()

    return {
        "message": f"{len(documents)} file(s) processed successfully.",
        "documents": documents,
        "errors": errors
    }


@router.get(
    "/documents",
    response_model=list[StudyDocumentResponse]
)
def list_documents(
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    return get_student_documents(
        db,
        current_student.id
    )


@router.get(
    "/documents/{document_id}",
    response_model=StudyDocumentResponse
)
def document_details(
    document_id: str,
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    try:

        return get_document(
            db,
            current_student.id,
            document_id
        )

    except LookupError:

        raise HTTPException(
            status_code=404,
            detail="Document not found."
        )


# @router.post(
#     "/chat",
#     response_model=TutorChatResponse
# )
# def tutor_chat(
#     request: TutorChatRequest,
#     db: Session = Depends(get_db),
#     current_student: Student = Depends(get_current_student)
# ):

#     question = request.question.strip()
#     document_ids = list(dict.fromkeys(
#         str(doc_id) for doc_id in request.document_ids
#     ))

#     if not question:
#         raise HTTPException(
#             status_code=400,
#             detail="Question cannot be empty."
#         )

#     try:

#         retriever = get_multiple_document_retriever(
#             db=db,
#             student_id=current_student.id,
#             document_ids=document_ids
#         )

#         result = answer_question(
#             retriever,
#             question
#         )

#         return TutorChatResponse(
#             document_ids=document_ids,
#             question=question,
#             answer=result["answer"],
#             sources=result["sources"]
#         )

#     except LookupError:

#         raise HTTPException(
#             status_code=404,
#             detail="Document not found."
#         )

#     except FileNotFoundError:

#         raise HTTPException(
#             status_code=503,
#             detail="Document index is unavailable."
#         )

#     except ValueError:

#         raise HTTPException(
#             status_code=400,
#             detail="Document or question could not be processed."
#         )

#     except Exception:

#         logger.exception("Tutor chat failed")

#         raise HTTPException(
#             status_code=500,
#             detail="Unable to generate an answer."
#         )

@router.post(
    "/chat",
    response_model=TutorChatResponse
)
def tutor_chat(
    request: TutorChatRequest,
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    question = request.question.strip()
    conversation_id = str(request.conversation_id)
    student_id = current_student.id

    if not question:
        raise HTTPException(
            status_code=400,
            detail="Question cannot be empty."
        )

    try:

        # Retrieve authorized conversation
        conversation = get_conversation(
            db,
            student_id,
            conversation_id
        )

        document_ids = conversation.document_ids

        state = StudentState(db, current_student)
        safe_question = state.redact(question)
        context = state.tutor(conversation, safe_question)
        if isinstance(context, RagContext):
            retriever = get_multiple_document_retriever(db, student_id, document_ids)
            db.rollback()
            result = answer_question(
                retriever=retriever, question=safe_question, student_context=context, redact=state.redact,
            )
        else:
            db.rollback()
            result = {"answer": explain_question(safe_question, student_context=context), "sources": []}
        # Persist question and answer
        save_chat_exchange(
            db=db,
            student_id=student_id,
            conversation_id=conversation_id,
            question=question,
            answer=result["answer"],
            sources=result["sources"]
        )

        return TutorChatResponse(
            conversation_id=conversation_id,
            document_ids=document_ids,
            question=question,
            answer=result["answer"],
            sources=result["sources"]
        )

    except LookupError:
        raise HTTPException(
            status_code=404,
            detail="Conversation or document not found."
        )

    except FileNotFoundError:
        raise HTTPException(
            status_code=503,
            detail="Document index unavailable."
        )

    except RoutingError:
        raise HTTPException(
            status_code=503,
            detail="No compatible Tutor model is configured for this request."
        )

    except ConvergenceError:
        raise HTTPException(status_code=503, detail="Unable to generate a Tutor answer.")

    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Unable to process the request."
        )

    except Exception as exc:
        db.rollback()

        logger.error("Tutor chat failed (%s)", type(exc).__name__)

        raise HTTPException(
            status_code=500,
            detail="Unable to generate an answer."
        )



@router.delete("/documents/{document_id}")
def remove_document(
    document_id: UUID,
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    try:

        return delete_document(
            db=db,
            student_id=current_student.id,
            document_id=str(document_id)
        )

    except LookupError:

        raise HTTPException(
            status_code=404,
            detail="Document not found."
        )

    except ValueError as exc:

        raise HTTPException(
            status_code=409,
            detail=str(exc)
        )

    except Exception as exc:

        db.rollback()
        logger.error("Document deletion failed (%s)", type(exc).__name__)

        raise HTTPException(
            status_code=500,
            detail="Unable to delete document."
        )



@router.post(
    "/conversations",
    response_model=ConversationResponse,
    status_code=201
)
def start_conversation(
    request: ConversationCreateRequest,
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    try:
        return create_conversation(
            db=db,
            student_id=current_student.id,
            document_ids=[
                str(doc_id)
                for doc_id in request.document_ids
            ],
            title=request.title
        )

    except LookupError:
        raise HTTPException(
            status_code=404,
            detail="Document not found."
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc)
        )


@router.get(
    "/conversations",
    response_model=list[ConversationResponse]
)
def list_conversations(
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    return get_student_conversations(
        db,
        current_student.id
    )


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=list[TutorMessageResponse]
)
def conversation_messages(
    conversation_id: UUID,
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    try:
        return get_conversation_messages(
            db,
            current_student.id,
            str(conversation_id)
        )

    except LookupError:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found."
        )


@router.delete("/conversations/{conversation_id}")
def remove_conversation(
    conversation_id: UUID,
    db: Session = Depends(get_db),
    current_student: Student = Depends(get_current_student)
):

    try:
        return delete_conversation(
            db,
            current_student.id,
            str(conversation_id)
        )

    except LookupError:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found."
        )
