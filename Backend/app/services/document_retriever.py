from collections import defaultdict
from app.services.query_router import classify_query


def retrieve_context(retriever, question: str, k: int = 6):

    query_type = classify_query(question)

    if query_type == "hybrid":
        return retriever.retrieve(question, k=k)

    groups = defaultdict(list)

    for chunk in retriever.chunks:
        document_key = chunk.metadata.get(
            "document_id",
            chunk.metadata["source"]
        )

        groups[document_key].append(chunk)

    selected = []

    for chunks in groups.values():

        chunks.sort(
            key=lambda doc: doc.metadata["chunk_index"]
        )

        if query_type == "metadata":
            # Beginning of each document
            selected.extend(chunks[:6])

        elif query_type == "overview":
            # Representative chunks across the document
            count = len(chunks)

            indices = {
                0,
                count // 4,
                count // 2,
                (3 * count) // 4,
                count - 1
            }

            selected.extend(
                chunks[i] for i in sorted(indices)
            )

    # Include hybrid search results
    selected.extend(
        retriever.retrieve(question, k=k)
    )

    # Remove duplicate chunks
    unique = {}

    for doc in selected:
        chunk_id = doc.metadata["chunk_index"]
        unique.setdefault(chunk_id, doc)

    return list(unique.values())[:24]