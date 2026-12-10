from app.services.document_loader import load_document

file_path = input("Enter file path: ").strip().strip('"')

documents = load_document(file_path)

print("Total documents:", len(documents))

for doc in documents[:2]:
    print("\nMetadata:", doc.metadata)
    print("Content:", doc.page_content[:500])