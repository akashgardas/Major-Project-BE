import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session

from app import main
from app.core.config import settings
from app.core.database import Base, get_db
from app.models import StudyDocument


ASSESSMENTS = "/api/v1/assessments"
DAILY = "/api/v1/daily-quizzes"
TUTOR = "/api/v1/tutor"
AUTH = "/api/v1/auth"
PASSWORD = "IntegrationOnly123!"


def gemini_response(prompt):
    if isinstance(prompt, list):
        return SimpleNamespace(text="A variable represents an unknown value. [1]")
    count, difficulty = re.search(r"Create exactly (\d+) .* at (\w+) difficulty", prompt).groups()
    return SimpleNamespace(text=json.dumps({"questions": [
        {
            "question_text": f"What is x in x + {index} = {index + 1}?",
            "options": ["1", "2", "3", "4"],
            "correct_option": 0,
            "explanation": f"Subtract {index} from both sides.",
            "subtopic": "Equations",
            "difficulty": difficulty,
        }
        for index in range(int(count))
    ]}))


class AppIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir="."))
        path = (Path(directory) / "integration.db").resolve().as_posix()
        self.engine = create_engine(f"sqlite:///{path}")
        self.addCleanup(self.engine.dispose)

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")

        self.enterContext(patch.object(main, "engine", self.engine))
        self.enterContext(patch.object(settings, "JWT_SECRET_KEY", "integration-tests-only"))

        def test_session():
            with Session(self.engine, autoflush=False) as db:
                yield db

        self.enterContext(patch.dict(main.app.dependency_overrides, {get_db: test_session}))
        self.client = self.enterContext(TestClient(main.app))

    def register(self, name):
        response = self.client.post(f"{AUTH}/register", json={
            "name": name, "email": f"{name.lower()}@example.edu", "password": PASSWORD,
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIn("refresh_token", response.cookies)
        payload = response.json()
        return payload["student"], {"Authorization": f"Bearer {payload['access_token']}"}

    def test_application_startup_and_routes(self):
        self.assertEqual(set(inspect(self.engine).get_table_names()), set(Base.metadata.tables))
        self.assertIn("daily_quiz_schedule_intervals", inspect(self.engine).get_table_names())
        paths = self.client.get("/openapi.json").json()["paths"]
        for route in (
            f"{AUTH}/login", f"{TUTOR}/chat", f"{ASSESSMENTS}/generate", f"{DAILY}/today",
            f"{DAILY}/challenges/{{challenge_id}}/extend", f"{DAILY}/notifications/unread-count",
            f"{DAILY}/notifications/{{notification_id}}/read", f"{DAILY}/notifications/read-all",
        ):
            self.assertIn(route, paths)
        for route in (f"{AUTH}/me", f"{TUTOR}/conversations", ASSESSMENTS, f"{DAILY}/notifications"):
            self.assertEqual(self.client.get(route).status_code, 401)
        cors = self.client.options(f"{DAILY}/today", headers={
            "Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        })
        self.assertEqual(cors.headers["access-control-allow-origin"], "http://localhost:5173")
        self.assertEqual(cors.headers["access-control-allow-credentials"], "true")

    def test_registered_identity_scoring_persistence_and_notifications(self):
        _, owner = self.register("Owner")
        _, other = self.register("Other")
        provider = Mock()
        provider.invoke.side_effect = gemini_response
        with patch("app.services.llm_service.get_llm", return_value=provider):
            quiz_response = self.client.post(f"{ASSESSMENTS}/generate", headers=owner, json={
                "topic": "Algebra", "question_count": 5, "difficulty": "medium",
            })
            self.assertEqual(quiz_response.status_code, 201, quiz_response.text)
            assessment = quiz_response.json()
            self.assertEqual(self.client.post(f"{DAILY}/challenges", headers=owner, json={
                "topic": "Algebra", "duration_days": 7, "questions_per_day": 1, "difficulty": "easy",
            }).status_code, 201)
            quiz_path = f"{DAILY}/today"
            daily = self.client.get(quiz_path, headers=owner).json()
            self.assertEqual(self.client.get(quiz_path, headers=owner).json(), daily)
        self.assertEqual(provider.invoke.call_count, 2)
        for resource, questions in (
            (f"{ASSESSMENTS}/{assessment['id']}", assessment["questions"]),
            (f"{DAILY}/quizzes/{daily['id']}", daily["questions"]),
        ):
            with self.subTest(resource=resource):
                self.assertNotIn("correct_option", questions[0])
                self.assertNotIn("explanation", questions[0])
                path = f"{resource}/results"
                self.assertEqual(self.client.get(path, headers=owner).status_code, 404)
                payload = {"answers": [
                    {"question_id": question["id"], "selected_option": 0} for question in questions
                ]}
                result = self.client.post(f"{resource}/submit", headers=owner, json=payload)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["accuracy"], 100)
                self.assertEqual(result.json()["questions"][0]["correct_option"], 0)
                self.assertEqual(self.client.get(path, headers=owner).json(), result.json())
                self.assertEqual(self.client.post(f"{resource}/submit", headers=owner, json=payload).status_code, 409)
                self.assertEqual(self.client.get(path, headers=other).status_code, 404)
        notifications = f"{DAILY}/notifications"
        notice = self.client.get(notifications, headers=owner).json()[0]
        self.assertEqual(self.client.get(f"{notifications}/unread-count", headers=owner).json(), {"unread_count": 1})
        self.assertEqual(self.client.get(notifications, headers=other).json(), [])
        self.assertEqual(self.client.post(f"{notifications}/{notice['id']}/read", headers=other).status_code, 404)
        self.assertTrue(self.client.post(f"{notifications}/{notice['id']}/read", headers=owner).json()["read_at"])
        self.assertEqual(self.client.post(f"{notifications}/read-all", headers=owner).json(), {"marked_read": 0})

    def test_login_refresh_logout_and_tutor_chat(self):
        student, _ = self.register("Tutor")
        _, other = self.register("Other")
        login = self.client.post(f"{AUTH}/login", json={"email": student["email"], "password": PASSWORD})
        self.assertEqual(login.status_code, 200, login.text)
        login_refresh = login.cookies["refresh_token"]
        refreshed = self.client.post(f"{AUTH}/refresh")
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertNotEqual(refreshed.cookies["refresh_token"], login_refresh)
        owner = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
        self.assertEqual(self.client.get(f"{AUTH}/me", headers=owner).json(), student)
        self.assertEqual(self.client.get(f"{AUTH}/me", headers={"Authorization": "Bearer invalid"}).status_code, 401)

        with Session(self.engine) as db:
            document = StudyDocument(
                student_id=student["id"], filename="algebra.pdf", file_type="pdf", file_size=10,
                file_path="fixture-only", status="ready",
            )
            db.add(document)
            db.flush()
            document_id = document.id
            db.commit()

        conversation = self.client.post(f"{TUTOR}/conversations", headers=owner, json={
            "document_ids": [document_id], "title": "Algebra practice",
        })
        self.assertEqual(conversation.status_code, 201, conversation.text)
        conversation_id = conversation.json()["id"]
        retrieved = SimpleNamespace(page_content="A variable represents an unknown value.", metadata={"page": 1})
        provider = Mock()
        provider.invoke.side_effect = gemini_response
        with (
            patch("app.api.tutor.get_multiple_document_retriever", return_value=Mock()),
            patch("app.services.rag_service.classify_query", return_value="semantic"),
            patch("app.services.rag_service.retrieve_context", return_value=[retrieved]),
            patch("app.services.rag_service.get_llm", return_value=provider),
        ):
            chat = self.client.post(f"{TUTOR}/chat", headers=owner, json={
                "conversation_id": conversation_id, "question": "What is a variable?",
            })
        self.assertEqual(chat.status_code, 200, chat.text)
        self.assertEqual(chat.json()["sources"][0]["reference"], 1)
        self.assertEqual(provider.invoke.call_args.args[0][-1].type, "human")
        messages = f"{TUTOR}/conversations/{conversation_id}/messages"
        self.assertEqual([item["role"] for item in self.client.get(messages, headers=owner).json()], ["user", "assistant"])
        self.assertEqual(self.client.get(messages, headers=other).status_code, 404)
        logout = self.client.post(f"{AUTH}/logout", headers=owner)
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(self.client.post(f"{AUTH}/refresh", json={"refresh_token": refreshed.cookies["refresh_token"]}).status_code, 401)
