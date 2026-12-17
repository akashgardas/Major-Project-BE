from app.services.document_loader import load_document
from app.services.chunking_service import chunk_documents
from app.services.vector_store_service import (
    create_vector_store,
    retrieve_with_scores
)

file_path = input("Enter file path: ").strip().strip('"')

# Document extraction
documents = load_document(file_path)

# Chunking
chunks = chunk_documents(documents)

print("Total chunks:", len(chunks))

# Create FAISS index
vector_store = create_vector_store(chunks)

print("Vector store created successfully")

# Question answering loop
while True:
    query = input("\nEnter question (or exit): ")

    if query.lower() == "exit":
        break

    results = retrieve_with_scores(
        vector_store,
        query,
        k=4
    )

    for i, (doc, score) in enumerate(results, start=1):

        print(f"\nResult {i}")
        print("Distance:", score)
        print("Metadata:", doc.metadata)
        print("Content:", doc.page_content)
        print("-" * 50)