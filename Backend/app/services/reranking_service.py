from functools import lru_cache
from sentence_transformers import CrossEncoder
from langchain_core.documents import Document


@lru_cache(maxsize=1)
def get_reranker():

    return CrossEncoder(
        "cross-encoder/ms-marco-MiniLM-L-6-v2",
        device="cpu"
    )


def rerank_documents(
    question: str,
    documents: list[Document],
    top_k: int = 6
) -> list[Document]:

    if not documents:
        return []

    pairs = [
        (question, doc.page_content)
        for doc in documents
    ]

    scores = get_reranker().predict(pairs)

    ranked = sorted(
        zip(documents, scores),
        key=lambda item: item[1],
        reverse=True
    )

    return [
        doc for doc, score in ranked[:top_k]
    ]