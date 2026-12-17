import json
import time
import csv

from app.services.rag_service import (
    build_rag_index,
    answer_question
)

path = input("Document path: ").strip().strip('"')

retriever = build_rag_index([path])

with open("evaluation/test_questions.json", encoding="utf-8") as file:
    questions = json.load(file)

results = []

for item in questions:

    print("\nQuestion:", item["question"])

    start = time.perf_counter()

    result = answer_question(
        retriever,
        item["question"]
    )

    elapsed = time.perf_counter() - start

    print("Expected:", item["expected_answer"])
    print("Generated:", result["answer"])
    print("Sources:", result["sources"])
    print(f"Response time: {elapsed:.2f} seconds")

    results.append({
        "id": item["id"],
        "category": item["category"],
        "question": item["question"],
        "expected_answer": item["expected_answer"],
        "generated_answer": result["answer"],
        "sources": json.dumps(result["sources"]),
        "response_time": round(elapsed, 2)
    })

with open(
    "evaluation/results.csv",
    "w",
    newline="",
    encoding="utf-8-sig"
) as file:

    writer = csv.DictWriter(
        file,
        fieldnames=results[0].keys()
    )

    writer.writeheader()
    writer.writerows(results)

print("\nEvaluation completed.")