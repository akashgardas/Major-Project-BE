"""Run the real app on loopback with a legacy account and mocked external services."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from itertools import count
import json
import os
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--frontend-port", type=int, required=True)
    parser.add_argument("--postgres-port", type=int)
    args = parser.parse_args()
    backend = Path(__file__).resolve().parents[1]
    workspace = args.workspace.resolve()
    if workspace.parent != backend or not workspace.name.startswith(".phase4-browser-db-") or any(workspace.iterdir()):
        parser.error("Use an empty browser fixture directory inside the backend.")
    os.chdir(workspace)
    sys.path.insert(0, str(backend))
    if args.postgres_port:
        import psycopg
        from psycopg import sql

        database = f"phase4_{uuid4().hex}"
        with psycopg.connect(
            host="127.0.0.1", port=args.postgres_port, user="phase4test", dbname="postgres", autocommit=True,
        ) as maintenance:
            maintenance.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        os.environ["DATABASE_URL"] = f"postgresql+psycopg://phase4test@127.0.0.1:{args.postgres_port}/{database}"
    else:
        os.environ["DATABASE_URL"] = f"sqlite:///{(workspace / 'fixture.db').as_posix()}"
    os.environ["JWT_SECRET"] = "student-integration-fixture-only"
    os.environ["CORS_ORIGINS"] = json.dumps([f"http://127.0.0.1:{args.frontend_port}"])

    import uvicorn
    from sqlalchemy import inspect, text

    from app import main
    from app.core.database import engine
    from app.core.security import hash_password
    from app.models import StudyDocument
    from test_app_integration import gemini_response
    from test_courses import curriculum
    from generation_fixtures import lesson_fixture, mock_text_generation

    with engine.begin() as connection:
        if inspect(connection).get_table_names():
            raise RuntimeError("The browser fixture requires an empty database.")
        connection.exec_driver_sql("""
            CREATE TABLE students (
                id VARCHAR(50) PRIMARY KEY, name VARCHAR(120) NOT NULL,
                email VARCHAR(255) UNIQUE NOT NULL, password_hash VARCHAR(255),
                created_at TIMESTAMP WITH TIME ZONE NOT NULL
            )
        """)
        connection.execute(text("""
            INSERT INTO students (id, name, email, password_hash, created_at)
            VALUES ('legacy-fixture', 'Legacy Student', 'legacy@example.edu', :password, :created_at)
        """), {"password": hash_password("FixtureOnly123!"), "created_at": datetime(2020, 4, 2, tzinfo=timezone.utc)})

    current_time = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    serial = count()
    provider = Mock()

    def generate(prompt, *, response_format="text"):
        if isinstance(prompt, str) and "Design a personalized long-term educational curriculum" in prompt:
            return SimpleNamespace(text=json.dumps(curriculum()))
        if isinstance(prompt, str) and "Write an educational lesson" in prompt:
            return SimpleNamespace(text=json.dumps(lesson_fixture()))
        response = gemini_response(prompt)
        if isinstance(prompt, list):
            return response
        data = json.loads(response.text)
        generation = next(serial)
        for question in data["questions"]:
            question["question_text"] = f"Set {generation}: {question['question_text']}"
        return SimpleNamespace(text=json.dumps(data))

    provider.invoke.side_effect = generate

    def persist_upload(db, student_id, filename, file_content):
        document = StudyDocument(
            student_id=student_id, filename=filename, file_type="txt", file_size=len(file_content),
            file_path="integration-fixture", status="ready", chunk_count=1,
        )
        db.add(document)
        db.commit()
        db.refresh(document)
        return document

    @main.app.post("/__fixture/next-day", include_in_schema=False)
    def advance_test_clock():
        nonlocal current_time
        current_time += timedelta(days=1)
        return {"date": current_time.date().isoformat()}

    def retrieved_for(retriever, *_args, **_kwargs):
        return [SimpleNamespace(
            page_content="A variable represents an unknown value.",
            metadata={"page": 1, "document_id": retriever.document_id},
        )]

    with ExitStack() as mocks, socket.socket() as listener:
        mocks.enter_context(mock_text_generation(provider.invoke))
        mocks.enter_context(patch("app.services.rag_service.classify_query", return_value="semantic"))
        mocks.enter_context(patch("app.services.rag_service.retrieve_context", side_effect=retrieved_for))
        mocks.enter_context(patch(
            "app.api.tutor.get_multiple_document_retriever",
            side_effect=lambda _db, _student, ids: SimpleNamespace(document_id=ids[0]),
        ))
        mocks.enter_context(patch("app.api.tutor.process_document", side_effect=persist_upload))
        mocks.enter_context(patch("app.services.daily_quiz_service.utc_now", side_effect=lambda: current_time))
        mocks.enter_context(patch("app.services.dashboard_service.utc_now", side_effect=lambda: current_time))
        listener.bind(("127.0.0.1", 0))
        print(f"FIXTURE_PORT={listener.getsockname()[1]}", flush=True)
        config = uvicorn.Config(main.app, log_level="warning", access_log=False, loop="asyncio", http="h11")
        uvicorn.Server(config).run(sockets=[listener])


if __name__ == "__main__":
    run()
