import json
import faiss
import re

from pathlib import Path
from uuid import UUID

from langchain_core.documents import Document
from langchain_community.vectorstores import FAISS
from langchain_community.docstore.in_memory import InMemoryDocstore

from app.services.embedding_service import get_embedding_model
from app.services.hybrid_retriever import HybridRetriever


BASE_DIR = Path(__file__).resolve().parents[2]

INDEX_DIR = BASE_DIR / "storage" / "vector_indexes"

INDEX_DIR.mkdir(parents=True, exist_ok=True)


def get_index_path(student_id: str, document_id: str):

    student_id = str(student_id)

    if not re.fullmatch(r"stu_[a-f0-9]{12}", student_id):
        raise ValueError("Invalid student ID.")

    document_id = str(UUID(document_id))

    return INDEX_DIR / student_id / document_id

def save_index(retriever, student_id: str, document_id: str):

    path = get_index_path(student_id, document_id)

    path.mkdir(parents=True, exist_ok=True)

    vector_store = retriever.vector_store

    # Save FAISS vectors
    faiss.write_index(
        vector_store.index,
        str(path / "index.faiss")
    )

    # Save chunks and metadata as JSON
    records = []

    for i in range(vector_store.index.ntotal):

        doc_id = vector_store.index_to_docstore_id[i]
        doc = vector_store.docstore.search(doc_id)

        records.append({
            "id": doc_id,
            "page_content": doc.page_content,
            "metadata": doc.metadata
        })

    with open(path / "chunks.json", "w", encoding="utf-8") as file:

        json.dump(records, file, ensure_ascii=False)

    return path


def load_index(student_id: str, document_id: str):

    path = get_index_path(student_id, document_id)

    if not (path / "index.faiss").exists():
        raise FileNotFoundError("Vector index not found.")

    index = faiss.read_index(
        str(path / "index.faiss")
    )

    with open(path / "chunks.json", encoding="utf-8") as file:
        records = json.load(file)

    chunks = []
    docstore_data = {}
    index_mapping = {}

    for i, record in enumerate(records):

        doc = Document(
            page_content=record["page_content"],
            metadata=record["metadata"]
        )

        chunks.append(doc)

        docstore_data[record["id"]] = doc
        index_mapping[i] = record["id"]

    vector_store = FAISS(
        embedding_function=get_embedding_model(),
        index=index,
        docstore=InMemoryDocstore(docstore_data),
        index_to_docstore_id=index_mapping
    )

    return HybridRetriever(vector_store, chunks)