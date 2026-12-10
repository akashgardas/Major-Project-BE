from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document

from app.services.embedding_service import get_embedding_model


def create_vector_store(chunks: list[Document]) -> FAISS:

    if not chunks:
        raise ValueError("No document chunks available.")

    return FAISS.from_documents(
        documents=chunks,
        embedding=get_embedding_model()
    )


def retrieve_documents(
    vector_store: FAISS,
    query: str,
    k: int = 4
) -> list[Document]:

    return vector_store.similarity_search(
        query=query,
        k=k
    )


def retrieve_with_scores(
    vector_store: FAISS,
    query: str,
    k: int = 4
):

    return vector_store.similarity_search_with_score(
        query=query,
        k=k
    )