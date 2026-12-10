from app.services.document_loader import load_document
from app.services.chunking_service import chunk_documents

file_path = input("Enter file path: ").strip().strip('"')

documents = load_document(file_path)
chunks = chunk_documents(documents)

print("Original documents:", len(documents))
print("Total chunks:", len(chunks))

for chunk in chunks[:3]:
    print("\nMetadata:", chunk.metadata)
    print("Length:", len(chunk.page_content))
    print("Content:", chunk.page_content)
    print("-" * 50)