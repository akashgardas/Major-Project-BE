from app.services.embedding_service import embed_texts, embed_query
import numpy as np

texts = [
    "Python is a programming language.",
    "Python supports object-oriented programming.",
    "Mumbai is a city in India."
]

embeddings = embed_texts(texts)

query = "What is Python?"
query_embedding = embed_query(query)

print("Total embeddings:", len(embeddings))
print("Vector dimensions:", len(embeddings[0]))
print("First 5 values:", embeddings[0][:5])

for text, vector in zip(texts, embeddings):
    similarity = np.dot(query_embedding, vector)
    print(f"{similarity:.4f} : {text}")