from functools import lru_cache
from langchain_huggingface import HuggingFaceEmbeddings


@lru_cache(maxsize=1)
def get_embedding_model():
    return HuggingFaceEmbeddings(
        model_name="sentence-transformers/all-MiniLM-L6-v2",
        model_kwargs={"device": "cpu"},
        encode_kwargs={"normalize_embeddings": True}
    )


def embed_texts(texts: list[str]) -> list[list[float]]:
    return get_embedding_model().embed_documents(texts)


def embed_query(query: str) -> list[float]:
    return get_embedding_model().embed_query(query)