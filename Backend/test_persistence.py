from uuid import uuid4

from app.services.rag_service import (
    build_rag_index,
    answer_question
)

from app.services.storage_service import (
    save_index,
    load_index
)


student_id = str(uuid4())
document_id = str(uuid4())

path = input("File path: ").strip().strip('"')

# Build index
retriever = build_rag_index([path])

# Save index
saved_path = save_index(
    retriever,
    student_id,
    document_id
)

print("Index saved:", saved_path)
print("Student ID:", student_id)
print("Document ID:", document_id)

# Remove original retriever
del retriever

# Restore saved index
retriever = load_index(
    student_id,
    document_id
)

print("Index loaded successfully.")

while True:

    question = input("\nAsk a question: ")

    if question.lower() == "exit":
        break

    result = answer_question(
        retriever,
        question
    )

    print("\nAnswer:", result["answer"])
    print("\nSources:", result["sources"])