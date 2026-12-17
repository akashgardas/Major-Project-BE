from pathlib import Path
from uuid import uuid4, UUID
import shutil
import re

from sqlalchemy.orm import Session

from copy import deepcopy
from app.services.hybrid_retriever import HybridRetriever

from app.models import StudyDocument
from app.services.document_loader import SUPPORTED_EXTENSIONS
from app.services.rag_service import build_rag_index
from app.services.storage_service import (
    save_index,
    load_index,
    get_index_path
)


BASE_DIR = Path(__file__).resolve().parents[2]
UPLOAD_DIR = BASE_DIR / "storage" / "uploads"

MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 MB

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def process_document(
    db: Session,
    student_id: str,
    filename: str,
    file_content: bytes
):

    student_id = str(student_id)

    if not re.fullmatch(r"stu_[a-f0-9]{12}", student_id):
        raise ValueError("Invalid student ID.")
    filename = Path(filename).name
    extension = Path(filename).suffix.lower()

    # Validate file
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("Unsupported file format.")

    if not file_content:
        raise ValueError("File is empty.")

    if len(file_content) > MAX_FILE_SIZE:
        raise ValueError("File exceeds 20 MB limit.")

    # Generate document ID
    document_id = str(uuid4())

    # Create student-specific directory
    upload_path = UPLOAD_DIR / student_id / document_id
    upload_path.mkdir(parents=True, exist_ok=False)

    file_path = upload_path / filename

    document = StudyDocument(
        id=document_id,
        student_id=student_id,
        filename=filename,
        file_type=extension,
        file_size=len(file_content),
        file_path=str(file_path.relative_to(BASE_DIR)),
        status="processing"
    )

    # Save file and database record
    try:
        file_path.write_bytes(file_content)

        db.add(document)
        db.commit()

    except Exception:
        db.rollback()
        shutil.rmtree(upload_path, ignore_errors=True)
        raise

    # Build and persist RAG index
    try:
        retriever = build_rag_index([str(file_path)])

        index_path = save_index(
            retriever,
            student_id,
            document_id
        )

        document.index_path = str(
            index_path.relative_to(BASE_DIR)
        )
        document.chunk_count = len(retriever.chunks)
        document.status = "ready"

        db.commit()

    except Exception:
        db.rollback()

        shutil.rmtree(
            get_index_path(student_id, document_id),
            ignore_errors=True
        )

        document.status = "failed"
        db.commit()
        raise

    db.refresh(document)

    return document


def get_student_documents(
    db: Session,
    student_id: str
):

    return (
        db.query(StudyDocument)
        .filter(
            StudyDocument.student_id == student_id
        )
        .order_by(StudyDocument.created_at.desc())
        .all()
    )

# Retrieve a specific document
def get_document(
    db: Session,
    student_id: str,
    document_id: str
):

    document = (
        db.query(StudyDocument)
        .filter(
            StudyDocument.id == document_id,
            StudyDocument.student_id == student_id
        )
        .first()
    )

    if document is None:
        raise LookupError("Document not found.")

    return document

# Load a student's document index
def get_document_retriever(
    db: Session,
    student_id: str,
    document_id: str
):

    document = get_document(
        db,
        student_id,
        document_id
    )

    if document.status != "ready":
        raise ValueError("Document is not ready.")

    return load_index(
        student_id,
        document_id
    )


def get_multiple_document_retriever(
    db: Session,
    student_id: str,
    document_ids: list[str]
):

    document_ids = list(dict.fromkeys(document_ids))

    if not document_ids:
        raise ValueError("Select at least one document.")

    if len(document_ids) > 5:
        raise ValueError("Select a maximum of 5 documents.")

    combined_store = None

    for document_id in document_ids:

        retriever = get_document_retriever(
            db,
            student_id,
            document_id
        )

        store = deepcopy(retriever.vector_store)

        # Preserve document identity
        for docstore_id in store.index_to_docstore_id.values():

            doc = store.docstore.search(docstore_id)

            doc.metadata["document_id"] = document_id

        if combined_store is None:
            combined_store = store
        else:
            combined_store.merge_from(store)

    combined_chunks = []

    for i in range(combined_store.index.ntotal):

        docstore_id = combined_store.index_to_docstore_id[i]

        doc = combined_store.docstore.search(docstore_id)

        # Ensure unique chunk indices across documents
        doc.metadata["chunk_index"] = i

        combined_chunks.append(doc)

    return HybridRetriever(
        combined_store,
        combined_chunks
    )


def delete_document(
    db: Session,
    student_id: str,
    document_id: str
):

    # Verify document ownership
    document = get_document(
        db,
        student_id,
        document_id
    )

    if document.status == "processing":
        raise ValueError(
            "Document is currently being processed."
        )

    # Generate trusted storage paths
    index_path = get_index_path(
        student_id,
        document_id
    )

    upload_path = (
        UPLOAD_DIR / student_id / document_id
    )

    # Prevent new chat requests from loading this index
    document.status = "deleting"
    db.commit()

    try:

        # Delete original uploaded file directory
        if upload_path.exists():
            shutil.rmtree(upload_path)

        # Delete FAISS index directory
        if index_path.exists():
            shutil.rmtree(index_path)

        # Delete database record
        db.delete(document)
        db.commit()

    except Exception:
        db.rollback()
        raise

    return {
        "message": "Document deleted successfully.",
        "document_id": document_id
    }