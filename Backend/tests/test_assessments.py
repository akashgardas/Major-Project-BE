import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.api.assessments import router
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.models import Assessment, AssessmentAnswer, AssessmentResult, Student
from app.rosetta.handler import ProviderError
from app.services.question_generation import QuestionGenerationError, generate_questions, validate_questions
from app.services.question_scoring import ScoringQuestion, score_questions
from generation_fixtures import mock_text_generation


BASE_URL = "/api/v1/assessments"
INPUT = {"topic": "  Algebra  ", "difficulty": "medium", "question_count": 5}


def question_payload():
    return {
        "questions": [
            {
                "question_text": f"What is x when x + {index} = {index + 1}?",
                "options": ["1", "2", "3", "4"],
                "correct_option": 0,
                "explanation": f"Subtract {index} from both sides.",
                "subtopic": "Equations" if index < 3 else "Variables",
                "difficulty": "medium",
            }
            for index in range(5)
        ]
    }


class QuestionEngineTests(unittest.TestCase):
    def test_rejects_malformed_questions(self):
        for changes in (
            {"options": ["1", "2", "3"]},
            {"options": ["Paris", " PARIS ", "Lyon", "Nice"]},
            {"options": ["1", "2", "3", " "]},
            {"correct_option": 4},
            {"correct_option": True},
            {"correct_option": "0"},
            {"explanation": " "},
            {"difficulty": "hard"},
            {"subtopic": "Equations\x00"},
        ):
            with self.subTest(changes=changes):
                payload = question_payload()
                payload["questions"][0].update(changes)
                with self.assertRaises(ValueError):
                    validate_questions(json.dumps(payload), "medium", 5)

    def test_rejects_duplicate_stems_and_wrong_count(self):
        payload = question_payload()
        payload["questions"][1]["question_text"] = payload["questions"][0]["question_text"].upper().replace(" ", "  ")
        with self.assertRaisesRegex(ValueError, "distinct"):
            validate_questions(json.dumps(payload), "medium", 5)
        payload["questions"].pop()
        with self.assertRaisesRegex(ValueError, "count"):
            validate_questions(json.dumps(payload), "medium", 5)

    def test_retries_provider_and_validation_errors(self):
        valid = "```json\n" + json.dumps(question_payload()) + "\n```"
        provider = Mock(side_effect=[
            ProviderError("Unavailable", status_code=503), AIMessage(content="{}"), AIMessage(content=valid),
        ])
        with mock_text_generation(provider):
            self.assertEqual(len(generate_questions("Algebra", "medium", 5)), 5)
            self.assertEqual(provider.call_count, 3)
        provider = Mock(return_value=AIMessage(content="{}"))
        with mock_text_generation(provider):
            with self.assertRaises(QuestionGenerationError):
                generate_questions("Algebra", "medium", 5)
            self.assertEqual(provider.call_count, 3)

    def test_deterministic_scoring_groups_subtopics(self):
        questions = [
            ScoringQuestion("a", 0, "Equations"),
            ScoringQuestion("b", 1, "  EQUATIONS "),
            ScoringQuestion("c", 2, "Variables"),
        ]
        score = score_questions(questions, {"c": 2, "b": 0, "a": 0})
        self.assertEqual((score.correct_count, score.question_count, score.accuracy), (2, 3, 66.67))
        self.assertEqual([item.accuracy for item in score.subtopic_accuracy], [50.0, 100.0])
        self.assertEqual(score.revision_recommendations, ["Review Equations and retry the questions you missed."])
        with self.assertRaises(ValueError):
            score_questions(questions, {"a": 0, "b": 1, "foreign": 2})


class AssessmentApiTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir="."))
        self.engine = create_engine(f"sqlite:///{(Path(directory) / 'assessments.db').resolve().as_posix()}")
        self.addCleanup(self.engine.dispose)

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")

        Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add_all([
                Student(id="owner", name="Owner", email="owner@example.edu"),
                Student(id="other", name="Other", email="other@example.edu"),
            ])
            db.commit()
        self.enterContext(patch.object(settings, "JWT_SECRET_KEY", "assessment-tests-only"))
        self.owner = {"Authorization": f"Bearer {create_access_token('owner')}"}
        self.other = {"Authorization": f"Bearer {create_access_token('other')}"}
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")

        def test_session():
            with Session(self.engine, autoflush=False) as db:
                yield db

        app.dependency_overrides[get_db] = test_session
        self.app = app
        self.client = self.enterContext(TestClient(app))

    def generate(self):
        with mock_text_generation(Mock(return_value=AIMessage(content=json.dumps(question_payload())))):
            response = self.client.post(f"{BASE_URL}/generate", json=INPUT, headers=self.owner)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    @staticmethod
    def answers_for(assessment):
        return [
            {"question_id": question["id"], "selected_option": int(index % 2 == 1)}
            for index, question in enumerate(assessment["questions"])
        ]

    def test_no_answer_leakage_and_student_ownership(self):
        assessment = self.generate()
        resource = f"{BASE_URL}/{assessment['id']}"
        self.assertEqual(assessment["topic"], "Algebra")
        self.assertEqual(assessment["status"], "pending")
        retrieved = self.client.get(resource, headers=self.owner).json()
        self.assertEqual(retrieved, assessment)
        for question in retrieved["questions"]:
            self.assertEqual(set(question), {"id", "question_text", "options", "subtopic", "difficulty"})
        self.assertEqual(self.client.get(f"{resource}/results", headers=self.owner).status_code, 404)
        for path in (resource, f"{resource}/results"):
            self.assertEqual(self.client.get(path, headers=self.other).status_code, 404)
        answers = self.answers_for(assessment)
        self.assertEqual(
            self.client.post(f"{resource}/submit", json={"answers": answers}, headers=self.other).status_code, 404
        )
        self.assertEqual(self.client.get(BASE_URL, headers=self.other).json(), [])
        history = self.client.get(BASE_URL, headers=self.owner).json()
        self.assertNotIn("questions", history[0])
        self.assertIsNone(history[0]["accuracy"])
        self.assertEqual(self.client.get(BASE_URL).status_code, 401)

    def test_invalid_submissions_leave_assessment_pending_and_valid_submission_persists(self):
        assessment = self.generate()
        resource = f"{BASE_URL}/{assessment['id']}"
        answers = self.answers_for(assessment)
        for invalid in (
            answers[:-1], answers[:-1] + [answers[0]],
            answers[:-1] + [{"question_id": "foreign", "selected_option": 0}],
            answers[:-1] + [{"question_id": answers[-1]["question_id"], "selected_option": "0"}],
        ):
            response = self.client.post(f"{resource}/submit", json={"answers": invalid}, headers=self.owner)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(self.client.get(f"{resource}/results", headers=self.owner).status_code, 404)

        submitted = self.client.post(f"{resource}/submit", json={"answers": answers}, headers=self.owner)
        self.assertEqual(submitted.status_code, 200, submitted.text)
        result = submitted.json()
        self.assertEqual((result["status"], result["correct_count"], result["accuracy"]), ("submitted", 3, 60))
        self.assertEqual(result["questions"][1]["correct_option"], 0)
        self.assertEqual(result["questions"][1]["selected_option"], 1)
        self.assertFalse(result["questions"][1]["is_correct"])
        self.assertIn("Subtract", result["questions"][1]["explanation"])
        self.assertEqual([row["accuracy"] for row in result["subtopic_accuracy"]], [50, 66.67])
        self.assertEqual(len(result["revision_recommendations"]), 2)
        self.assertEqual(self.client.get(f"{resource}/results", headers=self.owner).json(), result)
        self.assertEqual(self.client.get(f"{resource}/results", headers=self.other).status_code, 404)
        self.assertNotIn("correct_option", self.client.get(resource, headers=self.owner).json()["questions"][0])
        self.assertEqual(self.client.get(BASE_URL, headers=self.owner).json()[0]["status"], "submitted")
        repeated = self.client.post(f"{resource}/submit", json={"answers": answers}, headers=self.owner)
        self.assertEqual(repeated.status_code, 409)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AssessmentAnswer)), 5)

    def test_concurrent_submissions_accept_one_result(self):
        assessment = self.generate()
        resource = f"{BASE_URL}/{assessment['id']}"
        answers = self.answers_for(assessment)
        barrier = Barrier(2)

        def score_at_same_time(questions, selected):
            barrier.wait(timeout=10)
            return score_questions(questions, selected)

        def submit():
            with TestClient(self.app) as client:
                return client.post(f"{resource}/submit", json={"answers": answers}, headers=self.owner).status_code

        with patch("app.api.assessments.score_questions", side_effect=score_at_same_time):
            with ThreadPoolExecutor(max_workers=2) as executor:
                pending = [executor.submit(submit) for _ in range(2)]
                self.assertEqual(sorted(request.result() for request in pending), [200, 409])
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AssessmentResult)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(AssessmentAnswer)), 5)

    def test_invalid_input_and_failed_generation_do_not_create_assessments(self):
        provider = Mock(return_value=AIMessage(content="{}"))
        with mock_text_generation(provider):
            for changes in ({"question_count": 6}, {"question_count": 5.0}, {"topic": " "}, {"difficulty": "expert"}):
                response = self.client.post(f"{BASE_URL}/generate", json={**INPUT, **changes}, headers=self.owner)
                self.assertEqual(response.status_code, 422)
            provider.assert_not_called()
            response = self.client.post(f"{BASE_URL}/generate", json=INPUT, headers=self.owner)
            self.assertEqual(response.status_code, 502)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Assessment)), 0)
