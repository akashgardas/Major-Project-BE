import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session

from app import main
from app.core.config import settings
from app.core.database import get_db
from app.core.profile_migration import PROFILE_COLUMNS, migrate_student_profile
from app.core.security import create_access_token
from app.daily_quiz_models import DailyQuiz, DailyQuizChallenge, DailyQuizNotification, DailyQuizSubmission
from app.models import Assessment, AssessmentQuestion, AssessmentResult, StudyDocument, TutorConversation


PROFILE = "/api/v1/students/me"
DASHBOARD = "/api/v1/dashboard"
AUTH = "/api/v1/auth"
NOW = datetime(2030, 1, 6, 20, tzinfo=timezone.utc)  # January 7 in the challenge timezone
TODAY = date(2030, 1, 7)


class StudentDashboardTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir="."))
        database = (Path(directory) / "dashboard.db").resolve().as_posix()
        self.engine = create_engine(f"sqlite:///{database}")
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TABLE students (
                    id VARCHAR(50) PRIMARY KEY, name VARCHAR(120) NOT NULL,
                    email VARCHAR(255) NOT NULL UNIQUE, password_hash VARCHAR(255),
                    created_at DATETIME NOT NULL
                )
            """)
            connection.exec_driver_sql(
                "INSERT INTO students VALUES (?, ?, ?, ?, ?)",
                ("legacy", "Legacy Student", "legacy@example.edu", None, "2020-04-02 10:30:00"),
            )

        def test_session():
            with Session(self.engine, autoflush=False) as db:
                yield db

        self.enterContext(patch.object(main, "engine", self.engine))
        self.enterContext(patch.object(settings, "JWT_SECRET_KEY", "student-dashboard-tests-only"))
        self.enterContext(patch.dict(main.app.dependency_overrides, {get_db: test_session}))
        self.enterContext(patch("app.services.dashboard_service.utc_now", return_value=NOW))
        self.client = self.enterContext(TestClient(main.app))
        self.legacy = {"Authorization": f"Bearer {create_access_token('legacy')}"}

    def register(self):
        payload = {"name": "  Ada Lovelace  ", "email": "Ada@Example.EDU", "password": "FixtureOnly123!"}
        response = self.client.post(f"{AUTH}/register", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        login = self.client.post(f"{AUTH}/login", json={"email": payload["email"], "password": payload["password"]})
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(response.json()["student"], login.json()["student"])
        return login.json()["student"], {"Authorization": f"Bearer {login.json()['access_token']}"}

    def read(self, url, headers):
        response = self.client.get(url, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_profile_requires_bearer_and_returns_registered_identity(self):
        for url in (PROFILE, *(f"{DASHBOARD}/{path}" for path in ("summary", "activity", "performance"))):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 401)
                self.assertEqual(self.client.get(url, headers={"Authorization": "Bearer invalid"}).status_code, 401)
        self.assertEqual(self.client.patch(PROFILE, json={"name": "Unknown"}).status_code, 401)
        student, headers = self.register()
        profile = self.read(PROFILE, headers)
        self.assertEqual({key: profile[key] for key in student}, student)
        self.assertEqual(profile["name"], "Ada Lovelace")
        self.assertEqual(profile["email"], "ada@example.edu")
        self.assertIsNotNone(profile["created_at"])
        self.assertEqual(set(profile), {
            "id", "name", "email", "created_at", "educational_level", "interests",
            "learning_goals", "preferred_difficulty", "daily_learning_target",
        })

    def test_updates_validation_and_legacy_migration(self):
        migrate_student_profile(self.engine)
        nullable_columns = {column["name"] for column in inspect(self.engine).get_columns("students")
                            if column["nullable"]}
        self.assertTrue(set(PROFILE_COLUMNS).issubset(nullable_columns))
        profile = self.read(PROFILE, self.legacy)
        self.assertEqual(profile["created_at"], "2020-04-02T10:30:00Z")
        self.assertEqual({field: profile[field] for field in PROFILE_COLUMNS}, dict.fromkeys(PROFILE_COLUMNS))
        student, other = self.register()
        changes = {
            "name": "  Jane Doe ", "educational_level": " Undergraduate ", "interests": [" Biology "],
            "learning_goals": " Review cells ", "preferred_difficulty": "medium", "daily_learning_target": 30,
        }
        result = self.client.patch(PROFILE, headers=self.legacy, json=changes)
        self.assertEqual(result.status_code, 200, result.text)
        updated = result.json()
        self.assertEqual(updated, {
            **profile, "name": "Jane Doe", "educational_level": "Undergraduate", "interests": ["Biology"],
            "learning_goals": "Review cells", "preferred_difficulty": "medium", "daily_learning_target": 30,
        })
        self.assertEqual(self.read(f"{AUTH}/me", self.legacy)["name"], "Jane Doe")
        self.assertEqual(self.read(PROFILE, other)["name"], student["name"])
        for invalid in (
            {"id": student["id"]}, {"email": student["email"]}, {"password_hash": "private-value"},
            {"name": None}, {"name": "  "}, {"educational_level": "x" * 121}, {"learning_goals": "a\x00b"},
            {"interests": [" "]}, {"interests": ["a"] * 21}, {"preferred_difficulty": "unknown"},
            {"daily_learning_target": 0}, {"daily_learning_target": 1441}, {"daily_learning_target": "30"},
            {"daily_learning_target": True},
        ):
            with self.subTest(invalid=invalid):
                response = self.client.patch(PROFILE, headers=self.legacy, json=invalid)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("private-value", response.text)
        self.assertEqual(self.read(PROFILE, self.legacy), updated)
        response = self.client.patch(PROFILE, headers=self.legacy, json={"interests": [], "learning_goals": None})
        self.assertEqual(response.json(), {**updated, "interests": [], "learning_goals": None})
        self.assertEqual(self.read(PROFILE, self.legacy), response.json())

    def assert_empty_dashboard(self, headers):
        self.assertEqual(self.read(f"{DASHBOARD}/summary", headers), {
            "completed_assessments": 0, "average_assessment_percentage": None, "completed_daily_quizzes": 0,
            "current_daily_quiz_streak": 0, "longest_daily_quiz_streak": 0, "daily_quiz_accuracy": None,
            "active_challenge": None, "today_daily_quiz": None, "uploaded_documents": 0, "tutor_conversations": 0,
        })
        self.assertEqual(self.read(f"{DASHBOARD}/activity", headers), [])
        self.assertEqual(self.read(f"{DASHBOARD}/performance", headers), {"assessments": [], "weak_subtopics": []})

    def add_assessment(self, assessment_id, subtopics, correct_answers):
        with Session(self.engine) as db:
            db.add(Assessment(
                id=assessment_id, student_id="legacy", topic=assessment_id, difficulty="easy",
                question_count=len(subtopics),
            ))
            db.flush()
            db.add_all([
                AssessmentQuestion(
                    id=f"{assessment_id}-{index}", assessment_id=assessment_id, position=index,
                    question_text=f"Question {index}", options=["a", "b", "c", "d"], correct_option=0,
                    explanation="Fixture explanation", subtopic=subtopic, difficulty="easy",
                )
                for index, subtopic in enumerate(subtopics)
            ])
            db.commit()
        answers = [
            {"question_id": f"{assessment_id}-{index}", "selected_option": 0 if correct else 1}
            for index, correct in enumerate(correct_answers)
        ]
        if answers:
            response = self.client.post(
                f"/api/v1/assessments/{assessment_id}/submit", headers=self.legacy, json={"answers": answers},
            )
            self.assertEqual(response.status_code, 200, response.text)
            with Session(self.engine) as db:
                db.get(AssessmentResult, assessment_id).submitted_at = NOW + timedelta(days=1, minutes=len(answers))
                db.commit()

    def add_daily_quizzes(self):
        with Session(self.engine) as db:
            for challenge_id, status, start, end, per_day in (
                ("older", "expired", 1, 5, 1), ("active", "active", 6, 12, 3),
            ):
                db.add(DailyQuizChallenge(
                    id=challenge_id, student_id="legacy", status=status, topic=challenge_id, timezone="Asia/Kolkata",
                    difficulty="easy", duration_days=end - start + 1, questions_per_day=per_day,
                    starts_on=date(2030, 1, start), ends_on=date(2030, 1, end),
                    created_at=datetime(2030, 1, start, tzinfo=timezone.utc),
                ))
            db.flush()
            for day, challenge_id, score, total in (
                (1, "older", 1, 1), (2, "older", 1, 1), (5, "older", 0, 1),
                (6, "active", 2, 3), (7, "active", None, 3),
            ):
                db.add(DailyQuiz(
                    id=f"quiz-{day}", challenge_id=challenge_id, quiz_date=date(2030, 1, day),
                    difficulty="easy", questions=[{}] * total,
                ))
                if score is not None:
                    db.flush()
                    db.add(DailyQuizSubmission(
                        quiz_id=f"quiz-{day}", answers={}, correct_count=score,
                        accuracy=round(100 * score / total, 2),
                        submitted_at=datetime(2030, 1, day, 8, tzinfo=timezone.utc),
                    ))
            db.commit()

    def test_dashboard_aggregates_and_isolates_submitted_activity(self):
        _, other = self.register()
        self.assert_empty_dashboard(other)
        self.add_assessment("first", ["Algebra"] * 3 + ["Geometry"] * 2, [False, False, True, True, True])
        self.add_assessment("second", ["algebra"] + ["Calculus"] * 9, [True] + [False] * 9)
        self.add_assessment("pending", ["Algebra"] * 5, [])
        self.add_daily_quizzes()
        with Session(self.engine) as db:
            db.add_all([
                StudyDocument(id="document", student_id="legacy", filename="study.pdf", file_type="pdf",
                              file_size=10, file_path="private/location", created_at=NOW),
                TutorConversation(id="conversation", student_id="legacy", title="Tutor session",
                                  created_at=NOW - timedelta(days=2), updated_at=NOW + timedelta(minutes=1)),
            ])
            db.commit()

        summary = self.read(f"{DASHBOARD}/summary", self.legacy)
        self.assertEqual(summary["completed_assessments"], 2)
        self.assertEqual(summary["average_assessment_percentage"], 35)
        self.assertEqual(summary["completed_daily_quizzes"], 4)
        self.assertEqual(summary["daily_quiz_accuracy"], 66.67)
        self.assertEqual(summary["current_daily_quiz_streak"], 2)
        self.assertEqual(summary["longest_daily_quiz_streak"], 2)
        self.assertEqual(summary["uploaded_documents"], 1)
        self.assertEqual(summary["tutor_conversations"], 1)
        challenge = summary["active_challenge"]
        self.assertEqual((challenge["id"], challenge["completed_days"], challenge["progress_percent"]), ("active", 1, 14.29))
        self.assertEqual(summary["today_daily_quiz"], {
            "challenge_id": "active", "quiz_id": "quiz-7", "quiz_date": TODAY.isoformat(), "completed": False,
        })

        activity = self.read(f"{DASHBOARD}/activity?limit=5", self.legacy)
        self.assertEqual([(row["id"], row["type"]) for row in activity], [
            ("second", "assessment_completed"), ("first", "assessment_completed"),
            ("conversation", "tutor_conversation"), ("document", "document_uploaded"), ("quiz-6", "daily_quiz_completed"),
        ])
        self.assertEqual(activity[2]["occurred_at"], "2030-01-06T20:01:00Z")
        self.assertEqual(activity[-1]["challenge_id"], "active")
        self.assertNotIn("private/location", str(activity))
        performance = self.read(f"{DASHBOARD}/performance?limit=2", self.legacy)
        self.assertEqual([(row["id"], row["accuracy"]) for row in performance["assessments"]],
                         [("second", 10), ("first", 60)])
        self.assertEqual(performance["weak_subtopics"], [
            {"subtopic": "Calculus", "correct_count": 0, "question_count": 9, "accuracy": 0},
            {"subtopic": "Algebra", "correct_count": 2, "question_count": 4, "accuracy": 50},
        ])
        limited = self.read(f"{DASHBOARD}/performance?limit=1", self.legacy)
        self.assertEqual(limited, {key: value[:1] for key, value in performance.items()})
        for path in ("activity", "performance"):
            for limit in (0, 101):
                response = self.client.get(f"{DASHBOARD}/{path}?limit={limit}", headers=self.legacy)
                self.assertEqual(response.status_code, 422)
        self.assert_empty_dashboard(other)

    def test_today_after_completion_and_stale_active_challenge(self):
        self.add_daily_quizzes()
        with Session(self.engine) as db:
            challenge = db.get(DailyQuizChallenge, "active")
            challenge.status = "completed"
            challenge.closed_on = TODAY
            db.add(DailyQuizSubmission(quiz_id="quiz-7", answers={}, correct_count=3, accuracy=100, submitted_at=NOW))
            db.commit()
        summary = self.read(f"{DASHBOARD}/summary", self.legacy)
        self.assertIsNone(summary["active_challenge"])
        self.assertTrue(summary["today_daily_quiz"]["completed"])
        self.assertEqual(summary["current_daily_quiz_streak"], 3)
        with Session(self.engine) as db:
            db.get(DailyQuizChallenge, "active").status = "active"
            db.commit()
        with patch("app.services.dashboard_service.utc_now", return_value=NOW + timedelta(days=8)):
            summary = self.read(f"{DASHBOARD}/summary", self.legacy)
        self.assertIsNone(summary["active_challenge"])
        self.assertIsNone(summary["today_daily_quiz"])
        self.assertEqual(summary["current_daily_quiz_streak"], 0)
        self.assertEqual(summary["longest_daily_quiz_streak"], 3)
        with Session(self.engine) as db:
            self.assertEqual(db.get(DailyQuizChallenge, "active").status, "active")
            self.assertEqual(db.scalar(select(func.count()).select_from(DailyQuizNotification)), 0)
