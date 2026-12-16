"""Measure local retrieval and workflows through existing application components."""
import json
from functools import partial
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
from langchain_huggingface import HuggingFaceEmbeddings
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.main import app
from app.models import Student
from app.orchestration.router import select_model
from app.rosetta.handler import ProviderError
from app.rosetta.schemas import GenerationResponse
from app.services.hybrid_retriever import HybridRetriever

from .fixtures import mcqs
from .orchestration_benchmark import REGISTRY, elapsed


def retrieval_trials(data, snapshot):
    embeddings = HuggingFaceEmbeddings(
        model_name=str(snapshot), model_kwargs={"device": "cpu", "local_files_only": True},
        encode_kwargs={"normalize_embeddings": True},
    )
    chunks = [Document(page_content=row["text"], metadata={"chunk_index": row["id"]}) for row in data["documents"]]
    index = FAISS.from_documents(chunks, embeddings)
    hybrid = HybridRetriever(index, chunks)
    methods = {"semantic": index.similarity_search, "hybrid": hybrid.retrieve}
    # Warm both paths once before recording per-query latency.
    for search in methods.values():
        search(data["retrieval"][0]["question"], k=2)
    for number, row in enumerate(data["retrieval"]):
        order = tuple(methods) if number % 2 == 0 else tuple(reversed(methods))
        for arm in order:
            started = perf_counter_ns()
            results = methods[arm](row["question"], k=2)
            duration = elapsed(started)
            retrieved = [doc.metadata["chunk_index"] for doc in results]
            hits = len(set(retrieved) & set(row["relevant"]))
            yield {
                "experiment": "retrieval", "case": row["id"], "arm": arm, "latency_ms": duration,
                "retrieved": retrieved, "relevant": row["relevant"], "k": 2, "hits": hits,
                "precision": hits / 2, "recall": hits / len(row["relevant"]),
            }


def workflow_trials(data):
    base = "/api/v1/planner/workflows"
    assessments = "/api/v1/assessments"
    for row in data["workflows"]:
        db_path = (Path.cwd() / (row["id"] + ".db")).as_posix()
        engine = create_engine(f"sqlite:///{db_path}")
        calls = []

        def db_session():
            with Session(engine, autoflush=False) as db:
                yield db

        def execute(provider, model, request, _timeout):
            calls.append(provider)
            if row.get("provider_error"):
                raise ProviderError("Synthetic provider rejection", status_code=400)
            text = json.dumps(mcqs(data, difficulty="medium")) if request.response_format == "json_object" else (
                data["education"][0]["answer"]
            )
            return GenerationResponse(text=text, model=model, finish_reason="stop")

        def read(response, status=200):
            if response.status_code != status:
                raise RuntimeError(f"{row['id']}: expected HTTP {status}, received {response.status_code}")
            return response.json()

        try:
            Base.metadata.create_all(engine)
            with Session(engine) as db:
                db.add(Student(id="research", name="Synthetic Learner", email="research@example.invalid"))
                db.commit()
            headers = {"Authorization": f"Bearer {create_access_token('research')}"}
            with (patch.dict(app.dependency_overrides, {get_db: db_session}),
                  patch("app.services.llm_service.route_generation", new=partial(select_model, registry=REGISTRY)),
                  patch("app.services.llm_service._execute_generation", new=execute),
                  TestClient(app, headers=headers) as client):
                started = perf_counter_ns()
                workflow = read(client.post(base, json={"objective": row["objective"]}), 201)
                url = f"{base}/{workflow['id']}"
                transitions = [workflow["status"]]
                for _ in range(5):
                    if workflow["status"] == "awaiting_approval" and row.get("approve", True):
                        workflow = read(client.post(f"{url}/approve", json={"step_id": workflow["pending_approvals"][0]}))
                    elif workflow["status"] == "awaiting_student":
                        assessment = assessments + "/" + workflow["student_participation"]["assessment_id"]
                        questions = read(client.get(assessment))["questions"]
                        read(client.post(assessment + "/submit", json={"answers": [
                            {"question_id": question["id"], "selected_option": 0} for question in questions
                        ]}))
                        workflow = read(client.post(f"{url}/continue"))
                    else:
                        break
                    transitions.append(workflow["status"])
                persisted = read(client.get(url))
                duration = elapsed(started)
            yield {
                "experiment": "workflow", "case": row["id"], "arm": "planner", "latency_ms": duration,
                "completed": persisted["status"] == "completed",
                "completion_expected": row["expected"] == "completed",
                "expected": row["expected"], "observed": persisted["status"], "transitions": transitions,
                "expected_kind": row["kind"], "observed_kind": persisted["workflow_type"],
                "correct": (persisted["status"] == row["expected"] and persisted["workflow_type"] == row["kind"]
                            and persisted["status"] == workflow["status"]),
                "provider_calls": len(calls), "completed_actions": persisted["completed_actions"],
            }
        finally:
            engine.dispose()
