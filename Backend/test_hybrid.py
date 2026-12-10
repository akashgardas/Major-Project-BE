from app.services.document_loader import load_document
from app.services.chunking_service import chunk_documents
from app.services.vector_store_service import create_vector_store
from app.services.hybrid_retriever import HybridRetriever

path = input("File path: ").strip().strip('"')

documents = load_document(path)
chunks = chunk_documents(documents)

vector_store = create_vector_store(chunks)

retriever = HybridRetriever(vector_store, chunks)

while True:

    query = input("\nAsk a question: ")

    if query.lower() == "exit":
        break

    results = retriever.retrieve(query)

    for i, doc in enumerate(results, start=1):
        print(f"\nResult {i}")
        print("Metadata:", doc.metadata)
        print("Content:", doc.page_content)
        print("-" * 50)