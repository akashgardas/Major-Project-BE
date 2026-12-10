from app.services.document_loader import load_document

file_path = input("Enter file path: ").strip().strip('"')

documents = load_document(file_path)

for doc in documents[:6]:
    print("\nMetadata:", doc.metadata)
    print(doc.page_content)
    print("-" * 60)