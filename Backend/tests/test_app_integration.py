import json
import os
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

import httpx
from fastapi.testclient import TestClient
from google.genai.types import GenerateContentResponse
from pydantic import SecretStr
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session

from app import main
from app.core.config import settings
from app.core.database import Base, get_db
from app.models import Assessment, AssessmentResult, Student, StudyDocument, TutorConversation
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL
from app.orchestration.tasks import TaskType
from app.rosetta.gemini import GeminiProvider
from app.rosetta.groq import GroqProvider
from app.rosetta.handler import GenerationHandler
from app.services.llm_service import RosettaLLM


ASSESSMENTS = "/api/v1/assessments"
DAILY = "/api/v1/daily-quizzes"
TUTOR = "/api/v1/tutor"
AUTH = "/api/v1/auth"
PASSWORD = "IntegrationOnly123!"
GROQ_MODEL = "openai/gpt-oss-20b"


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


def mock_gemini_sdk():
    client = Mock()

    def generate(*, model, contents, config):
        prompt = contents[-1]["parts"][0]["text"]
        if config.response_mime_type == "application/json":
            response = gemini_response(prompt)
        else:
            response = gemini_response([prompt])
        return GenerateContentResponse(candidates=[{
            "content": {"role": "model", "parts": [{"text": response.text}]},
            "finish_reason": "STOP",
        }])

    client.models.generate_content.side_effect = generate
    llm = RosettaLLM(GenerationHandler(model=GEMINI_DEFAULT_MODEL, provider=GeminiProvider(client)))
    return llm, client.models.generate_content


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
        self.enterContext(patch.dict(os.environ, {"GOOGLE_API_KEY": "mock-key", "LLM_MODEL": GEMINI_DEFAULT_MODEL}))
        self.enterContext(patch.object(settings, "GROQ_MODEL", GROQ_MODEL))
        self.enterContext(patch.object(settings, "GROQ_API_KEY", SecretStr("mock-groq-key")))
        self.enterContext(patch.object(settings, "LLM_TASK_PROVIDER_ORDER", {}))
        self.enterContext(patch.object(settings, "LLM_JUDGE_ENABLED", False))
        self.enterContext(patch.object(settings, "LLM_MAX_GENERATION_ATTEMPTS", 3))
        self.enterContext(patch.object(settings, "LLM_EXECUTION_MONITORING_ENABLED", True))
        self.execution_events = []
        self.enterContext(patch("app.services.llm_service.publish_executions", self.execution_events.extend))

        def test_session():
            with Session(self.engine, autoflush=False) as db:
                yield db

        self.enterContext(patch.dict(main.app.dependency_overrides, {get_db: test_session}))
        self.client = self.enterContext(TestClient(main.app))

    def mock_routed_providers(self):
        gemini, generate = mock_gemini_sdk()
        groq_requests = []

        def respond(request):
            payload = json.loads(request.content)
            groq_requests.append(payload)
            self.assertEqual(payload["model"], GROQ_MODEL)
            prompt = payload["messages"][-1]["content"]
            structured = payload.get("response_format") == {"type": "json_object"}
            reply = gemini_response(prompt if structured else [prompt])
            return httpx.Response(200, json={
                "model": GROQ_MODEL,
                "choices": [{
                    "index": 0, "message": {"role": "assistant", "content": reply.text}, "finish_reason": "stop",
                }],
            })

        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(respond)))
        adapter = GroqProvider(model=GROQ_MODEL, api_key=SecretStr("mock-groq-key"), client=client)
        groq = RosettaLLM(GenerationHandler(model=GROQ_MODEL, provider=adapter))
        providers = {"gemini": gemini, "groq": groq}
        self.enterContext(patch(
            "app.services.llm_service.get_llm", side_effect=lambda provider="gemini": providers[provider],
        ))
        return generate, groq_requests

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
        self.assertIn("llm_execution_logs", inspect(self.engine).get_table_names())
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
        generate, groq_requests = self.mock_routed_providers()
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
        generate.assert_called_once()
        self.assertEqual(generate.call_args.kwargs["config"].response_mime_type, "application/json")
        self.assertEqual(len(groq_requests), 1)
        self.assertEqual(groq_requests[0]["response_format"], {"type": "json_object"})
        self.assertEqual([(row.task, row.outcome) for row in self.execution_events if row.kind == "request"], [
            (TaskType.ASSESSMENT_GENERATION, "succeeded"), (TaskType.DAILY_QUIZ_GENERATION, "succeeded"),
        ])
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
        retrieved = SimpleNamespace(
            page_content=f"A variable represents an unknown value. Notes by {student['email']}.",
            metadata={"page": 1, "document_id": document_id, "source": "private filename.pdf"},
        )
        generate, groq_requests = self.mock_routed_providers()
        retriever = Mock()
        question = "What is the title of this document on variables?"
        with (
            patch("app.api.tutor.get_multiple_document_retriever", return_value=retriever),
            patch("app.services.rag_service.retrieve_context", return_value=[retrieved]) as retrieve_context,
            patch("app.services.rag_service.rerank_documents", return_value=[retrieved]) as rerank,
        ):
            chat = self.client.post(f"{TUTOR}/chat", headers=owner, json={
                "conversation_id": conversation_id, "question": question,
            })
            follow_up = self.client.post(f"{TUTOR}/chat", json={
                "conversation_id": conversation_id, "question": "Can you explain that again?",
            }, headers={**owner, "X-Request-ID": "untrusted-client-correlation"})
        self.assertEqual(chat.status_code, 200, chat.text)
        self.assertEqual(chat.json()["sources"][0]["reference"], 1)
        self.assertEqual(follow_up.status_code, 200, follow_up.text)
        retrieve_context.assert_called_once_with(retriever, question, k=6)
        rewritten = "A variable represents an unknown value. [1]"
        retriever.retrieve.assert_called_once_with(rewritten, k=12)
        rerank.assert_called_once_with(rewritten, retriever.retrieve.return_value, top_k=6)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(len(groq_requests), 1)
        first, rewrite, answer = [row for row in self.execution_events if row.kind == "request"]
        self.assertEqual([row.task for row in (first, rewrite, answer)], [
            TaskType.RAG_RESPONSE, TaskType.QUERY_REWRITE, TaskType.RAG_RESPONSE,
        ])
        self.assertNotEqual(first.request_id, rewrite.request_id)
        self.assertEqual(rewrite.request_id, answer.request_id)
        self.assertEqual(str(UUID(answer.request_id)), answer.request_id)
        answer = generate.call_args
        answer_text = answer.kwargs["contents"][-1]["parts"][0]["text"]
        for text in (groq_requests[0]["messages"][-1]["content"], answer_text):
            payload = json.loads(text)
            self.assertTrue(payload["conversation_history"])
            self.assertIn(question, json.dumps(payload["conversation_history"]))
        self.assertIn("A variable represents an unknown value.", payload["study_material"])
        for private in (student["email"], document_id, "private filename.pdf"):
            self.assertNotIn(private, answer_text)
        system = answer.kwargs["config"].system_instruction
        self.assertIn("Cite supporting sources", system.parts[0].text)
        messages = f"{TUTOR}/conversations/{conversation_id}/messages"
        self.assertEqual(
            [item["role"] for item in self.client.get(messages, headers=owner).json()],
            ["user", "assistant", "user", "assistant"],
        )
        self.assertEqual(self.client.get(messages, headers=other).status_code, 404)
        logout = self.client.post(f"{AUTH}/logout", headers=owner)
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(self.client.post(f"{AUTH}/refresh", json={"refresh_token": refreshed.cookies["refresh_token"]}).status_code, 401)

    def test_general_tutor_uses_gemini_without_retrieval(self):
        _, owner = self.register("GeneralTutor")
        _, other = self.register("Other")
        generate, groq_requests = self.mock_routed_providers()
        conversation = self.client.post(f"{TUTOR}/conversations", headers=owner, json={"document_ids": []})
        self.assertEqual(conversation.status_code, 201, conversation.text)
        payload = {"conversation_id": conversation.json()["id"], "question": "What is a variable?"}
        with patch("app.api.tutor.get_multiple_document_retriever") as retrieve:
            chat = self.client.post(f"{TUTOR}/chat", headers=owner, json=payload)
            self.assertEqual(self.client.post(f"{TUTOR}/chat", headers=other, json=payload).status_code, 404)
            retrieve.assert_not_called()
        self.assertEqual(chat.status_code, 200, chat.text)
        self.assertEqual(chat.json()["sources"], [])
        self.assertEqual(chat.json()["document_ids"], [])
        generate.assert_called_once()
        self.assertEqual(groq_requests, [])
        summary, = [row for row in self.execution_events if row.kind == "request"]
        self.assertEqual(summary.task, TaskType.TUTOR_EXPLANATION)

    def test_foreign_document_link_in_owned_conversation_never_reaches_generation(self):
        student, owner = self.register("PromptOwner")
        other, _ = self.register("ForeignDocumentOwner")
        with Session(self.engine) as db:
            document = StudyDocument(
                student_id=other["id"], filename="private.pdf", file_type="pdf", file_size=10,
                file_path="fixture-only", status="ready",
            )
            db.add(document)
            db.flush()
            conversation = TutorConversation(student_id=student["id"], document_ids=[document.id])
            db.add(conversation)
            db.flush()
            conversation_id = conversation.id
            db.commit()
        generate, groq_requests = self.mock_routed_providers()
        chat = self.client.post(f"{TUTOR}/chat", headers=owner, json={
            "conversation_id": conversation_id, "question": "Summarize the document.",
        })
        self.assertEqual(chat.status_code, 404)
        generate.assert_not_called()
        self.assertEqual(groq_requests, [])

    def test_assessment_context_keeps_the_selected_topic_difficulty_and_question_count(self):
        student, owner = self.register("StudyPreference")
        with Session(self.engine) as db:
            profile = db.get(Student, student["id"])
            profile.preferred_difficulty = "easy"
            profile.interests = ["Unrelated sculpture"]
            past = Assessment(student_id=student["id"], topic="Linear algebra", difficulty="easy", question_count=5)
            db.add(past)
            db.flush()
            db.add(AssessmentResult(
                assessment_id=past.id, correct_count=1, accuracy=20, submitted_at=datetime.now(timezone.utc),
                subtopic_accuracy=[{"subtopic": "Matrix multiplication", "correct_count": 1, "question_count": 5}],
                revision_recommendations=[],
            ))
            db.commit()

        generate, groq_requests = self.mock_routed_providers()
        response = self.client.post(f"{ASSESSMENTS}/generate", headers=owner, json={
            "topic": "Linear algebra", "difficulty": "hard", "question_count": 10,
        })
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["topic"], "Linear algebra")
        self.assertEqual(response.json()["difficulty"], "hard")
        self.assertEqual(len(response.json()["questions"]), 10)
        generate.assert_called_once()
        prompt = generate.call_args.kwargs["contents"][-1]["parts"][0]["text"]
        self.assertIn("Create exactly 10 educational multiple-choice questions at hard difficulty.", prompt)
        self.assertIn("Matrix multiplication", prompt)
        for private in (student["name"], student["email"], student["id"], "Unrelated sculpture", "preferred_difficulty"):
            self.assertNotIn(private, prompt)
        self.assertEqual(groq_requests, [])

    def test_rejected_tutor_output_is_not_saved(self):
        _, owner = self.register("NoRejectedHistory")
        generate, groq_requests = self.mock_routed_providers()
        generate.side_effect = None
        generate.return_value = GenerateContentResponse(candidates=[{
            "content": {"role": "model", "parts": [{"text": "Partial answer"}]}, "finish_reason": "MAX_TOKENS",
        }])
        conversation = self.client.post(f"{TUTOR}/conversations", headers=owner, json={"document_ids": []})
        self.assertEqual(conversation.status_code, 201, conversation.text)
        conversation_id = conversation.json()["id"]
        with patch.object(settings, "LLM_TASK_PROVIDER_ORDER", {"tutor_explanation": ("gemini",)}):
            chat = self.client.post(f"{TUTOR}/chat", headers=owner, json={
                "conversation_id": conversation_id, "question": "What is a prime number?",
            })
        self.assertEqual(chat.status_code, 503, chat.text)
        history = self.client.get(f"{TUTOR}/conversations/{conversation_id}/messages", headers=owner)
        self.assertEqual(history.json(), [])
        self.assertEqual(generate.call_count, 3)
        self.assertEqual(groq_requests, [])
