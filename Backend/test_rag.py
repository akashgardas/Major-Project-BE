from app.services.rag_service import (
    build_rag_index,
    answer_question
)

file_paths = []

print("Enter file paths. Type 'done' to finish.")

while True:

    path = input("File path: ").strip().strip('"')

    if path.lower() == "done":
        break

    if path:
        file_paths.append(path)

if not file_paths:
    raise ValueError("No files provided.")

vector_store = build_rag_index(file_paths)

print("\nAI Tutor is ready!")

while True:

    question = input("\nAsk a question: ")

    if question.lower() == "exit":
        break

    if not question.strip():
        continue

    result = answer_question(
        vector_store,
        question
    )

    print("\nAnswer:")
    print(result["answer"])

    print("\nRetrieved Sources:")

    for source in result["sources"]:
        print(source)