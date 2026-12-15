import json
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.api.daily_quizzes import router
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.daily_quiz_models import DailyQuiz, DailyQuizChallenge, DailyQuizNotification, DailyQuizSubmission
from app.models import Student
from app.services.daily_quiz_service import adaptive_difficulty
from generation_fixtures import mock_text_generation

BASE = "/api/v1/daily-quizzes"
INPUT = {"topic": "  Algebra  ", "duration_days": 7, "questions_per_day": 1, "difficulty": "medium"}


def questions(prompt, serial):
    size, difficulty = re.search(r"Create exactly (\d+) educational multiple-choice questions at (\w+) difficulty", prompt).groups()
    return json.dumps({"questions": [
        {
            "question_text": f"What is x in equation #{serial}-{index}?",
            "options": ["1", "2", "3", "4"],
            "correct_option": 0,
            "explanation": "Subtract the constant from both sides.",
            "subtopic": "Equations",
            "difficulty": difficulty,
        }
        for index in range(int(size))
    ]})


class DailyQuizTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir="."))
        engine = create_engine(f"sqlite:///{(Path(directory) / 'daily.db').resolve().as_posix()}")
        self.engine = engine
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")

        Base.metadata.create_all(engine)
        with Session(engine) as db:
            db.add_all([
                Student(id="owner", name="Owner", email="owner@example.edu"),
                Student(id="other", name="Other", email="other@example.edu"),
            ])
            db.commit()

        self.enterContext(patch.object(settings, "JWT_SECRET_KEY", "daily-quiz-tests-only"))
        self.owner = {"Authorization": f"Bearer {create_access_token('owner')}"}
        self.other = {"Authorization": f"Bearer {create_access_token('other')}"}
        self.now = datetime(2030, 1, 1, 20, tzinfo=timezone.utc)
        self.enterContext(patch("app.services.daily_quiz_service.utc_now", side_effect=lambda: self.now))
        serials = count()
        self.provider = Mock(side_effect=lambda prompt, **_: AIMessage(content=questions(prompt, next(serials))))
        self.llm = Mock(invoke=self.provider)
        self.enterContext(mock_text_generation(lambda *args, **kwargs: self.llm.invoke(*args, **kwargs)))
        self.app = FastAPI()
        self.app.include_router(router, prefix="/api/v1")

        def test_session():
            with Session(engine, autoflush=False) as session:
                yield session

        self.app.dependency_overrides[get_db] = test_session
        self.client = self.enterContext(TestClient(self.app))

    def get(self, path, headers=None):
        return self.client.get(f"{BASE}{path}", headers=self.owner if headers is None else headers)

    def post(self, path, payload=None, headers=None):
        return self.client.post(f"{BASE}{path}", json=payload, headers=self.owner if headers is None else headers)

    def create(self, **changes):
        response = self.post("/challenges", {**INPUT, **changes})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def today(self):
        response = self.get("/today")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def answer_payload(quiz, option=0):
        return {"answers": [{"question_id": item["id"], "selected_option": option} for item in quiz["questions"]]}

    def submit(self, quiz, option=0):
        return self.post(f"/quizzes/{quiz['id']}/submit", self.answer_payload(quiz, option))

    def test_creation_uses_local_dates_and_rejects_invalid_configuration(self):
        self.assertIsNone(self.get("/challenges/active").json())
        for invalid in (
            {"topic": " "}, {"duration_days": 14}, {"duration_days": 7.0},
            {"questions_per_day": True}, {"questions_per_day": 4},
            {"difficulty": "expert"}, {"timezone": "UTC+05:30"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.post("/challenges", {**INPUT, **invalid}).status_code, 422)
        self.assertEqual(self.post("/challenges", INPUT, headers={}).status_code, 401)
        challenge = self.create()
        self.assertEqual(challenge["topic"], "Algebra")
        self.assertEqual(challenge["timezone"], "Asia/Kolkata")
        self.assertEqual((challenge["starts_on"], challenge["ends_on"]), ("2030-01-02", "2030-01-08"))
        self.assertEqual(challenge["remaining_days"], 7)
        self.assertEqual(self.post("/challenges", INPUT).status_code, 409)
        self.assertEqual(self.get("/challenges/active").json(), challenge)
        self.provider.assert_not_called()

    def test_sqlite_transactions_prevent_duplicate_quizzes_and_submissions(self):
        self.create()
        barrier = Barrier(2)

        def generate(prompt, **_):
            barrier.wait(timeout=10)
            return AIMessage(content=questions(prompt, 0))

        def request(method, path, payload=None):
            with TestClient(self.app) as client:
                return client.request(method, f"{BASE}{path}", json=payload, headers=self.owner)

        with patch.object(self.llm, "invoke", side_effect=generate), ThreadPoolExecutor(max_workers=2) as executor:
            pending = [executor.submit(request, "GET", "/today") for _ in range(2)]
            responses = [item.result() for item in pending]
            self.assertEqual([item.status_code for item in responses], [200, 200])
            self.assertEqual(responses[0].json(), responses[1].json())

        quiz = responses[0].json()
        self.assertEqual(self.today(), quiz)
        self.provider.assert_not_called()
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [
                executor.submit(request, "POST", f"/quizzes/{quiz['id']}/submit", self.answer_payload(quiz))
                for _ in range(2)
            ]
            self.assertEqual(sorted(item.result().status_code for item in pending), [200, 409])
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(DailyQuiz)), 1)
            self.assertEqual(db.scalar(select(func.count()).select_from(DailyQuizSubmission)), 1)

    def test_concurrent_challenge_creation_accepts_one(self):
        barrier = Barrier(2)

        def create():
            with TestClient(self.app) as client:
                barrier.wait(timeout=10)
                return client.post(f"{BASE}/challenges", json=INPUT, headers=self.owner).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [executor.submit(create) for _ in range(2)]
            self.assertEqual(sorted(item.result() for item in pending), [201, 409])
        self.assertEqual(len(self.get("/challenges").json()), 1)

    def test_scoring_and_answer_visibility(self):
        challenge = self.create(questions_per_day=3)
        quiz = self.today()
        path = f"/quizzes/{quiz['id']}"
        self.assertEqual(quiz["status"], "pending")
        self.assertEqual(set(quiz["questions"][0]), {"id", "question_text", "options", "subtopic", "difficulty"})
        self.assertEqual(self.get(f"{path}/results").status_code, 404)
        answers = self.answer_payload(quiz)["answers"]
        for invalid in (answers[:-1], answers[:-1] + [answers[0]],
                        answers[:-1] + [{"question_id": "unrelated", "selected_option": 0}]):
            self.assertEqual(self.post(f"{path}/submit", {"answers": invalid}).status_code, 422)
        answers[-1]["selected_option"] = 1
        submission = self.post(f"{path}/submit", {"answers": answers})
        self.assertEqual(submission.status_code, 200, submission.text)
        result = submission.json()
        self.assertEqual((result["correct_count"], result["accuracy"], result["status"]), (2, 66.67, "submitted"))
        self.assertFalse(result["questions"][-1]["is_correct"])
        self.assertEqual(result["questions"][-1]["correct_option"], 0)
        self.assertIn("Subtract", result["questions"][-1]["explanation"])
        self.assertEqual(self.get(f"{path}/results").json(), result)
        self.assertNotIn("correct_option", self.today()["questions"][0])
        self.assertEqual(self.submit(quiz).status_code, 409)
        detail = self.get(f"/challenges/{challenge['id']}").json()
        self.assertEqual((detail["completed_days"], detail["accuracy"]), (1, 66.67))
        self.assertEqual(detail["quizzes"][0]["status"], "submitted")

    def test_student_ownership_applies_to_every_resource(self):
        challenge = self.create()
        quiz = self.today()
        self.assertEqual(self.submit(quiz).status_code, 200)
        notice = self.get("/notifications").json()[0]
        for path in (f"/challenges/{challenge['id']}", f"/quizzes/{quiz['id']}/results"):
            self.assertEqual(self.get(path, self.other).status_code, 404)
        for path, payload in (
            (f"/challenges/{challenge['id']}/extend", {"duration_days": 7}),
            (f"/challenges/{challenge['id']}/cancel", None),
            (f"/quizzes/{quiz['id']}/submit", self.answer_payload(quiz)),
            (f"/notifications/{notice['id']}/read", None),
        ):
            self.assertEqual(self.post(path, payload, self.other).status_code, 404)
        self.assertEqual(self.get("/challenges", self.other).json(), [])
        self.assertEqual(self.get("/notifications", self.other).json(), [])
        self.assertEqual(self.get("/today", self.other).status_code, 404)

    def test_adaptation_uses_recent_scores_and_rejects_repeated_stems(self):
        self.create()
        first = self.today()
        self.assertEqual(first["difficulty"], "medium")
        self.assertEqual(self.submit(first).status_code, 200)
        self.now += timedelta(days=1)
        retry_sets = [
            AIMessage(content=questions("Create exactly 1 educational multiple-choice questions at hard difficulty", serial))
            for serial in (0, 100)
        ]
        with patch.object(self.llm, "invoke", side_effect=retry_sets) as provider:
            second = self.today()
            self.assertEqual(second["difficulty"], "hard")
            self.assertEqual(provider.call_count, 2)
            self.assertIn(first["questions"][0]["question_text"], provider.call_args.args[0])
        self.assertEqual(adaptive_difficulty("medium", [10, 20]), "easy")
        self.assertEqual(adaptive_difficulty("hard", [100]), "hard")
        self.assertEqual(adaptive_difficulty("easy", [0]), "easy")

    def test_missed_days_break_streaks_and_cannot_be_submitted(self):
        challenge = self.create()
        self.assertEqual(self.submit(self.today()).status_code, 200)
        self.now += timedelta(days=1)
        self.assertEqual(self.submit(self.today()).status_code, 200)
        self.now += timedelta(days=1)
        missed = self.today()
        self.assertEqual(self.get("/challenges/active").json()["current_streak"], 2)
        self.now += timedelta(days=1)
        self.assertEqual(self.get("/challenges/active").json()["current_streak"], 0)
        self.assertEqual(self.submit(missed).status_code, 409)
        self.assertEqual(self.submit(self.today()).status_code, 200)
        detail = self.get(f"/challenges/{challenge['id']}").json()
        self.assertEqual((detail["completed_days"], detail["current_streak"], detail["longest_streak"]), (3, 1, 2))
        self.assertEqual([quiz["status"] for quiz in detail["quizzes"]], ["submitted", "missed", "submitted", "submitted"])

    def test_expiry_extension_and_cancellation_keep_history(self):
        challenge = self.create(timezone="America/New_York")
        self.assertEqual(challenge["starts_on"], "2030-01-01")
        path = f"/challenges/{challenge['id']}"
        self.assertEqual(self.post(f"{path}/extend", {"duration_days": 7}).json()["ends_on"], "2030-01-14")
        self.now += timedelta(days=17)
        self.assertEqual(self.get("/today").status_code, 404)
        expired = self.get(path).json()
        self.assertEqual((expired["status"], expired["closed_on"]), ("expired", "2030-01-15"))
        extended = self.post(f"{path}/extend", {"duration_days": 7}).json()
        self.assertEqual((extended["status"], extended["duration_days"], extended["remaining_days"]), ("active", 21, 7))
        self.assertEqual(extended["ends_on"], "2030-01-24")
        self.assertEqual(self.get(path).json()["scheduled_intervals"], [
            {"starts_on": "2030-01-01", "ends_on": "2030-01-07"},
            {"starts_on": "2030-01-08", "ends_on": "2030-01-14"},
            {"starts_on": "2030-01-18", "ends_on": "2030-01-24"},
        ])
        self.assertEqual(self.post(f"{path}/cancel").json()["status"], "cancelled")
        self.assertEqual(self.post(f"{path}/extend", {"duration_days": 7}).status_code, 409)
        self.create(topic="Geometry")
        self.assertEqual({item["status"] for item in self.get("/challenges").json()}, {"active", "cancelled"})

    def test_legacy_intervals_preserve_known_dates_without_inventing_gaps(self):
        with Session(self.engine) as db:
            old_start = self.now.date() - timedelta(days=40)
            for challenge_id, calendar_days in (("continuous", 7), ("gapped", 20)):
                db.add(DailyQuizChallenge(
                    id=challenge_id, student_id="owner", topic="Algebra", difficulty="medium",
                    timezone="UTC", questions_per_day=1, duration_days=7 if challenge_id == "continuous" else 14,
                    status="expired",
                    starts_on=old_start, ends_on=old_start + timedelta(days=calendar_days - 1),
                ))
            db.commit()

        continuous = self.get("/challenges/continuous").json()["scheduled_intervals"]
        self.assertEqual(continuous, [{
            "starts_on": old_start.isoformat(),
            "ends_on": (old_start + timedelta(days=6)).isoformat(),
        }])
        for challenge_id, prior in (("continuous", continuous), ("gapped", [])):
            path = f"/challenges/{challenge_id}"
            self.assertEqual(self.get(path).json()["scheduled_intervals"], prior)
            self.assertEqual(self.post(f"{path}/extend", {"duration_days": 7}).status_code, 200)
            self.assertEqual(self.get(path).json()["scheduled_intervals"], [*prior, {
                "starts_on": self.now.date().isoformat(),
                "ends_on": (self.now.date() + timedelta(days=6)).isoformat(),
            }])
            self.assertEqual(self.post(f"{path}/cancel").status_code, 200)

    def test_completion_and_all_notification_events_are_deduplicated(self):
        challenge = self.create()
        first = self.get("/notifications").json()[0]
        marked = self.post(f"/notifications/{first['id']}/read").json()
        self.assertIsNotNone(marked["read_at"])
        self.assertEqual(self.get("/notifications/unread-count").json(), {"unread_count": 0})
        self.assertEqual(self.post(f"/notifications/{first['id']}/read").json(), marked)
        for _ in range(7):
            self.get("/challenges/active")
            self.get("/notifications/unread-count")
            self.assertEqual(self.submit(self.today()).status_code, 200)
            self.now += timedelta(days=1)
        closed = self.get(f"/challenges/{challenge['id']}").json()
        self.assertEqual((closed["status"], closed["completed_days"], closed["current_streak"]), ("completed", 7, 7))
        self.assertIsNone(self.get("/challenges/active").json())
        notifications = self.get("/notifications").json()
        kinds = [event["kind"] for event in notifications]
        self.assertEqual(kinds.count("quiz_available"), 7)
        self.assertEqual(kinds.count("two_days_remaining"), 1)
        self.assertEqual(kinds.count("final_day"), 1)
        self.assertEqual(kinds.count("challenge_completed"), 1)
        self.assertEqual(self.post("/notifications/read-all").json(), {"marked_read": 9})
        self.assertEqual(self.post("/notifications/read-all").json(), {"marked_read": 0})
        self.create(topic="Biology")
        self.now += timedelta(days=7)
        for _ in range(2):
            self.assertIsNone(self.get("/challenges/active").json())
            self.get("/notifications/unread-count")
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(DailyQuizNotification)
                                      .where(DailyQuizNotification.kind == "challenge_expired")), 1)

    def test_generation_crossing_local_midnight_does_not_store_stale_quiz(self):
        self.create()

        def generated_after_midnight(prompt, **_):
            self.now += timedelta(days=1)
            return AIMessage(content=questions(prompt, 200))

        with patch.object(self.llm, "invoke", side_effect=generated_after_midnight):
            self.assertEqual(self.get("/today").status_code, 409)
        with Session(self.engine) as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(DailyQuiz)), 0)
        self.assertEqual(self.today()["quiz_date"], "2030-01-03")
