import re
from rank_bm25 import BM25Okapi
from langchain_core.documents import Document


def tokenize(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


class HybridRetriever:

    def __init__(self, vector_store, chunks: list[Document]):
        self.vector_store = vector_store
        self.chunks = chunks

        tokenized_chunks = [
            tokenize(chunk.page_content)
            for chunk in chunks
        ]

        self.bm25 = BM25Okapi(tokenized_chunks)

    def keyword_search(self, query: str, k: int = 10):
        scores = self.bm25.get_scores(tokenize(query))

        ranked_indices = sorted(
            range(len(scores)),
            key=lambda i: scores[i],
            reverse=True
        )

        return [
            self.chunks[i]
            for i in ranked_indices[:k]
            if scores[i] > 0
        ]

    def retrieve(self, query: str, k: int = 6):

        semantic_results = self.vector_store.similarity_search(
            query, k=12
        )

        keyword_results = self.keyword_search(
            query, k=12
        )

        # Reciprocal Rank Fusion
        fused_scores = {}
        documents = {}

        for results in [semantic_results, keyword_results]:

            for rank, doc in enumerate(results, start=1):

                doc_id = doc.metadata["chunk_index"]

                documents[doc_id] = doc

                fused_scores[doc_id] = (
                    fused_scores.get(doc_id, 0)
                    + 1 / (60 + rank)
                )

        ranked_ids = sorted(
            fused_scores,
            key=fused_scores.get,
            reverse=True
        )

        return [
            documents[doc_id]
            for doc_id in ranked_ids[:k]
        ]