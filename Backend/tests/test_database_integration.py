import os
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from uuid import uuid4
from unittest.mock import Mock

import pymupdf
import pytest
from fastapi.testclient import TestClient
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, event, func, inspect, select
from sqlalchemy.orm import Session

from app import main
from app.core.database import Base, get_db
from app.core.profile_migration import PROFILE_COLUMNS
from app.daily_quiz_models import DailyQuizChallenge
from app.models import Student
from app.orchestration.execution_events import ExecutionEvent
from app.orchestration.execution_store import load_performance, store_executions
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL
from app.orchestration.planner import Planner
from app.orchestration.planner_schemas import CreateWorkflowRequest, ToolName
from app.orchestration.tasks import TaskType
from app.services.conversation_service import get_conversation_messages, get_recent_messages, save_chat_exchange
from generation_fixtures import mock_text_generation

PG_PORT = os.environ.get("LEARNSPHERE_TEST_PG_PORT")


@pytest.fixture(params=[
    "sqlite",
    pytest.param("postgresql", marks=pytest.mark.skipif(not PG_PORT, reason="Requires the disposable loopback cluster")),
])
def database(request, tmp_path, monkeypatch):
    if request.param == "postgresql":
        import psycopg
        from psycopg import sql

        database_name = f"phase9_{uuid4().hex}"
        with psycopg.connect(
            host="127.0.0.1", port=int(PG_PORT), user="phase4test", dbname="postgres", autocommit=True,
        ) as connection:
            connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
        url = f"postgresql+psycopg://phase4test@127.0.0.1:{PG_PORT}/{database_name}"
    else:
        url = f"sqlite:///{(tmp_path / 'integration.db').as_posix()}"
    engine = create_engine(url)
    if request.param == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")
    monkeypatch.setattr(main, "engine", engine)
    try:
        yield engine
    finally:
        engine.dispose()


def start_application():
    with TestClient(main.app) as client:
        assert client.get("/api/v1/health").status_code == 200


def test_legacy_startup_preserves_data_and_orders_concurrent_exchanges(database):
    with database.begin() as db:
        db.exec_driver_sql("""CREATE TABLE students (
            id VARCHAR(50) PRIMARY KEY, name VARCHAR(120) NOT NULL,
            email VARCHAR(255) UNIQUE NOT NULL, password_hash VARCHAR(255),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL
        )""")
        db.exec_driver_sql("""CREATE TABLE tutor_conversations (
            id VARCHAR(50) PRIMARY KEY, student_id VARCHAR(50) NOT NULL REFERENCES students(id) ON DELETE CASCADE,
            title VARCHAR(255) NOT NULL, document_ids JSON NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL, updated_at TIMESTAMP WITH TIME ZONE NOT NULL
        )""")
        db.exec_driver_sql("""CREATE TABLE tutor_messages (
            id VARCHAR(50) PRIMARY KEY, conversation_id VARCHAR(50) NOT NULL REFERENCES tutor_conversations(id) ON DELETE CASCADE,
            role VARCHAR(20) NOT NULL, content TEXT NOT NULL, sources JSON NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL
        )""")
        db.exec_driver_sql("INSERT INTO students (id, name, email, created_at) VALUES "
                           "('owner', 'Legacy Learner', 'legacy@example.edu', '2020-04-02T00:00:00Z')")
        db.exec_driver_sql("INSERT INTO tutor_conversations VALUES "
                           "('legacy-chat', 'owner', 'Legacy Tutor', '[]', '2020-04-02T00:00:00Z', '2020-04-02T00:00:00Z')")
        db.exec_driver_sql("INSERT INTO tutor_messages VALUES "
                           "('z-old', 'legacy-chat', 'user', 'Legacy question', '[]', '2020-04-02T00:00:00Z'), "
                           "('a-old', 'legacy-chat', 'assistant', 'Legacy reply', '[]', '2020-04-02T00:00:00Z')")
    start_application()
    start_application()
    inspector = inspect(database)
    assert set(inspector.get_table_names()) == set(Base.metadata.tables)
    assert set(PROFILE_COLUMNS) <= {column["name"] for column in inspector.get_columns("students")}
    assert any(item["name"] == "uq_tutor_messages_conversation_position" and item["unique"]
               for item in inspector.get_indexes("tutor_messages"))

    rendezvous = Barrier(2)

    def send(number):
        with Session(database) as db:
            rendezvous.wait(timeout=5)
            save_chat_exchange(db, "owner", "legacy-chat", f"Question {number}", f"Reply {number}", [])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(send, (1, 2)))
    with Session(database) as db:
        student = db.get(Student, "owner")
        assert student.name == "Legacy Learner" and student.email == "legacy@example.edu"
        assert all(getattr(student, column) is None for column in PROFILE_COLUMNS)
        messages = get_conversation_messages(db, "owner", "legacy-chat")
        assert [row.position for row in messages] == [None, None, 1, 2, 3, 4]
        assert [row.content for row in messages[:2]] == ["Legacy question", "Legacy reply"]
        for prompt, reply in zip(messages[2::2], messages[3::2]):
            assert (prompt.role, reply.role) == ("user", "assistant")
            assert prompt.content.split()[-1] == reply.content.split()[-1]
        assert get_recent_messages(db, "owner", "legacy-chat", limit=4) == messages[2:]


def test_fresh_startup_persists_planner_and_telemetry_with_concurrent_approvals(database):
    start_application()
    assert set(inspect(database).get_table_names()) == set(Base.metadata.tables)
    with Session(database, autoflush=False) as db:
        db.add(Student(id="owner", name="Learner", email="learner@example.edu"))
        db.commit()
        planner = Planner(db, db.get(Student, "owner"))
        first = planner.create(CreateWorkflowRequest(objective="Recommend a daily quiz for algebra"))
        second = planner.create(CreateWorkflowRequest(objective="Recommend a daily quiz for geometry"))
    assert first.pending_approvals == second.pending_approvals == [ToolName.CHALLENGE]

    rendezvous = Barrier(2)

    def approve():
        with Session(database, autoflush=False) as db:
            planner = Planner(db, db.get(Student, "owner"))
            rendezvous.wait(timeout=5)
            return planner.approve(first.id, ToolName.CHALLENGE)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(approve), pool.submit(approve)]
        left, right = [result.result(timeout=10) for result in results]
    assert left == right and left.status == "completed"
    with Session(database, autoflush=False) as db:
        planner = Planner(db, db.get(Student, "owner"))
        assert planner.status(first.id) == left
        blocked = planner.approve(second.id, ToolName.CHALLENGE)
        assert blocked.status == "failed" and blocked.errors[0].code == "active_challenge"
        assert db.scalar(select(func.count()).select_from(DailyQuizChallenge)) == 1

        task = TaskType.TUTOR_EXPLANATION
        key = ("gemini", GEMINI_DEFAULT_MODEL)
        now = datetime.now(timezone.utc)
        correlation = (str(uuid4()), str(uuid4()))
        store_executions(db, [
            ExecutionEvent(*correlation, task, "attempt", now, *key, "succeeded", attempt_number=1),
            ExecutionEvent(*correlation, task, "request", now, *key, "succeeded"),
        ])
        db.commit()
        metrics = load_performance(db, task, (key,), now=now)[key]
        assert metrics.attempt_count == metrics.request_count == 1
        assert metrics.success_rate == 1 and metrics.total_tokens.total is None


def test_upload_indexes_and_retrieves_owned_pdf_and_text(database, tmp_path, monkeypatch):
    class TestEmbeddings(Embeddings):
        def embed_query(self, text):
            return [1.0, 0.0]

        def embed_documents(self, texts):
            return [self.embed_query(text) for text in texts]

    embeddings = TestEmbeddings()
    monkeypatch.setattr("app.services.vector_store_service.get_embedding_model", lambda: embeddings)
    monkeypatch.setattr("app.services.storage_service.get_embedding_model", lambda: embeddings)
    monkeypatch.setattr("app.services.document_service.BASE_DIR", tmp_path)
    monkeypatch.setattr("app.services.document_service.UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr("app.services.storage_service.INDEX_DIR", tmp_path / "indexes")

    def sessions():
        with Session(database, autoflush=False) as session:
            yield session

    monkeypatch.setitem(main.app.dependency_overrides, get_db, sessions)
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "A variable represents an unknown value.")
        study_pdf = pdf.tobytes()
    base = "/api/v1/tutor"
    provider = Mock(return_value=AIMessage(content="A variable represents an unknown value [1]."))
    with TestClient(main.app) as client, mock_text_generation(provider):
        def register(email):
            response = client.post("/api/v1/auth/register", json={
                "name": "Test Learner", "email": email, "password": "FixturePassword123!",
            })
            assert response.status_code == 201
            return {"Authorization": f"Bearer {response.json()['access_token']}"}

        owner = register("materials-owner@example.edu")
        other = register("other-student@example.edu")
        uploaded = client.post(f"{base}/documents/upload", headers=owner, files=[
            ("files", ("variables.pdf", study_pdf, "application/pdf")),
            ("files", ("algebra.txt", b"An equation states that two expressions are equal.", "text/plain")),
        ])
        assert uploaded.is_success, uploaded.text
        payload = uploaded.json()
        assert payload["errors"] == []
        assert all(document["status"] == "ready" and document["chunk_count"] > 0 for document in payload["documents"])
        document_ids = [document["id"] for document in payload["documents"]]
        assert len(list((tmp_path / "indexes").glob("*/*/index.faiss"))) == 2
        selection = {"document_ids": document_ids, "title": "Real upload fixture"}
        assert client.post(f"{base}/conversations", headers=other, json=selection).status_code == 404
        conversation = client.post(f"{base}/conversations", headers=owner, json=selection).json()
        question = {"conversation_id": conversation["id"], "question": "What is the title of the study material?"}
        response = client.post(f"{base}/chat", headers=owner, json=question)
        assert response.status_code == 200, response.text
        sources = response.json()["sources"]
        assert {source["source"] for source in sources} == {"variables.pdf", "algebra.txt"}
        assert next(source for source in sources if source["source"] == "variables.pdf")["page"] == 1
        messages = provider.call_args.args[0]
        material = json.loads(messages[-1].content)["study_material"]
        assert "A variable represents an unknown value." in material
        assert "An equation states that two expressions are equal." in material
        assert client.post(f"{base}/chat", headers=other, json=question).status_code == 404
        provider.assert_called_once()
