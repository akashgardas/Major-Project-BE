import json
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.database import Base
from app.daily_quiz_models import DailyQuiz, DailyQuizChallenge, DailyQuizSubmission
from app.models import Assessment, AssessmentResult, Student, TutorConversation, TutorMessage
from app.orchestration.student_context import RagContext, document_context
from app.orchestration.student_state import StudentState

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


class StudentStateTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = self.enterContext(Session(engine))
        self.student = Student(id="student-ivy", name="Ivy Example", email="ivy@example.test")
        self.other = Student(id="student-other", name="Other Student", email="other@example.test")
        self.db.add_all([self.student, self.other])
        self.db.flush()
        self.state = StudentState(self.db, self.student)

    def conversation(self, key, *, student=None, documents=()):
        conversation = TutorConversation(id=key, student_id=(student or self.student).id, document_ids=list(documents))
        self.db.add(conversation)
        self.db.flush()
        return conversation

    def save_result(self, key, topic, subtopic, *, student=None, score=1, total=4, offset=0):
        assessment = Assessment(
            id=key, student_id=(student or self.student).id, topic=topic,
            difficulty="medium", question_count=total,
        )
        self.db.add(assessment)
        self.db.flush()
        self.db.add(AssessmentResult(
            assessment_id=key, correct_count=score, accuracy=100 * score / total,
            submitted_at=NOW + timedelta(days=offset), revision_recommendations=[],
            subtopic_accuracy=[{"subtopic": subtopic, "correct_count": score, "question_count": total}],
        ))
        self.db.flush()

    def test_new_student_has_empty_context(self):
        result = self.state.tutor(self.conversation("first-chat"), "What is algebra?")
        self.assertEqual(result.preferences.model_dump(exclude_defaults=True), {})
        self.assertEqual(result.history, [])
        self.assertEqual(result.weak_subtopics, [])
        self.assertEqual(self.state.assessment("algebra").model_dump(exclude_defaults=True), {})

    def test_relevant_learning_preferences_and_owned_weak_topics(self):
        self.student.educational_level = "Secondary school"
        self.student.interests = ["Linear algebra", "Photography"]
        self.student.learning_goals = "Master linear algebra this term. Learn portrait lighting."
        self.student.preferred_difficulty = "easy"
        self.save_result("algebra", "Linear algebra", "Matrix multiplication")
        self.save_result("history", "Ancient history", "Greek chronology", offset=1)
        self.save_result("foreign", "Linear algebra", "Foreign student's subtopic", student=self.other, score=0)
        self.save_result("perfect", "Linear algebra", "Vectors", score=4, offset=2)
        question = "Can you explain linear algebra?"
        result = self.state.tutor(self.conversation("algebra-chat"), question)
        self.assertEqual(result.preferences.model_dump(exclude_defaults=True), {
            "educational_level": "Secondary school", "interests": ["Linear algebra"],
            "learning_goal": "Master linear algebra this term.", "preferred_difficulty": "easy",
        })
        self.assertEqual(result.weak_subtopics, ["Matrix multiplication"])
        assessment = self.state.assessment("Linear algebra")
        self.assertEqual([row.accuracy for row in assessment.recent_performance], [100, 25])
        self.assertEqual(assessment.weak_subtopics, ["Matrix multiplication"])
        self.assertNotIn("preferred_difficulty", assessment.model_dump())

    def test_weak_subtopic_can_match_without_broad_topic_match(self):
        self.save_result("math", "Mathematics", "Prime numbers")
        self.save_result("science", "Mathematics", "Vectors")
        result = self.state.assessment("Prime numbers")
        self.assertEqual(result.weak_subtopics, ["Prime numbers"])
        self.assertEqual(result.recent_performance, [])

    def test_history_is_owned_recent_bounded_and_redacted(self):
        active = self.conversation("recent")
        different = self.conversation("different")
        foreign = self.conversation("foreign", student=self.other)
        for index in range(14):
            self.db.add(TutorMessage(
                conversation_id=active.id, role="user" if index % 2 else "assistant",
                created_at=NOW + timedelta(minutes=index),
                content=f"Turn {index}. Ivy Example, ivy@example.test, student-ivy. " + "x" * 1500,
            ))
        for conversation in (different, foreign):
            self.db.add(TutorMessage(conversation_id=conversation.id, role="user", content="foreign memory"))
        self.db.flush()
        result = self.state.tutor(active, "algebra")
        serialized = result.model_dump_json()
        self.assertLessEqual(sum(len(turn.content) for turn in result.history), 6000)
        self.assertTrue(result.history[-1].content.startswith("Turn 13."))
        self.assertTrue(all(len(turn.content) <= 1000 for turn in result.history))
        self.assertNotIn("Turn 0.", serialized)
        for private in ("foreign memory", self.student.name, self.student.email, self.student.id):
            self.assertNotIn(private, serialized)
        with self.assertRaises(LookupError):
            self.state.tutor(foreign, "algebra")

    def test_rag_context_filters_documents_and_bounds_body_without_exporting_metadata(self):
        self.save_result("algebra", "Algebra", "Equations")
        result = self.state.tutor(self.conversation("rag", documents=["owned-doc"]), "algebra")
        self.assertIsInstance(result, RagContext)
        self.assertNotIn("owned-doc", result.model_dump_json())
        self.assertNotIn("weak_subtopics", result.model_dump())
        docs = [
            SimpleNamespace(page_content="foreign text", metadata={"document_id": "foreign-doc"}),
            SimpleNamespace(page_content="unidentified text", metadata={}),
            *[SimpleNamespace(page_content="ivy@example.test " + "x" * 2200, metadata={
                "document_id": "owned-doc", "source": "personal filename.txt",
            }) for _ in range(8)],
        ]
        excerpts, sources = document_context(
            docs, allowed_document_ids=result.document_ids, redact=self.state.redact, limit=20,
        )
        payload = json.dumps([excerpt.model_dump() for excerpt in excerpts])
        self.assertEqual(len(excerpts), 6)
        self.assertLessEqual(sum(len(excerpt.content) for excerpt in excerpts), 9000)
        for private in ("foreign text", "unidentified text", "owned-doc", "personal filename.txt", self.student.email):
            self.assertNotIn(private, payload)
        self.assertEqual(sources[0]["reference"], 1)
        self.assertEqual(sources[0]["source"], "personal filename.txt")

    def test_daily_memory_uses_only_recent_submissions_and_preserves_adaptation(self):
        def challenge(key, student):
            return DailyQuizChallenge(
                id=key, student_id=student.id, topic="Algebra", difficulty="medium",
                questions_per_day=1, duration_days=7, timezone="UTC",
                starts_on=date(2030, 1, 1), ends_on=date(2030, 1, 7),
            )

        owned = challenge("owned", self.student)
        other = challenge("other", self.other)
        self.db.add_all([owned, other])
        self.db.flush()
        self.assertEqual(self.state.daily_quiz(owned).difficulty, "medium")
        for parent, scores in ((owned, [0, 80, 100, 100, None]), (other, [0])):
            for index, score in enumerate(scores):
                quiz = DailyQuiz(
                    id=f"{parent.id}-{index}", challenge_id=parent.id, quiz_date=parent.starts_on + timedelta(days=index),
                    difficulty="medium", questions=[{"question_text": f"{parent.id} stem {index}"}],
                )
                self.db.add(quiz)
                self.db.flush()
                if score is not None:
                    self.db.add(DailyQuizSubmission(
                        quiz_id=quiz.id, answers={}, accuracy=score, correct_count=int(score > 0), submitted_at=NOW,
                    ))
        self.db.flush()
        result = self.state.daily_quiz(owned)
        self.assertEqual(result.recent_accuracy, [80, 100, 100])
        self.assertEqual(result.difficulty, "hard")
        self.assertEqual(result.prior_questions, [f"owned stem {i}" for i in range(4, -1, -1)])
        self.assertNotIn("stem", result.model_dump_json())
        with self.assertRaises(LookupError):
            self.state.daily_quiz(other)
