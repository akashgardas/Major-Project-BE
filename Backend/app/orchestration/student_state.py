import re
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.daily_quiz_models import DailyQuiz, DailyQuizChallenge, DailyQuizSubmission
from app.models import Assessment, AssessmentResult, Student, TutorConversation
from app.orchestration.student_context import (
    AssessmentContext, DailyQuizContext, LearningPreferences, MemoryTurn, RagContext,
    TopicPerformance, TutorContext,
)
from app.services.conversation_service import get_recent_messages
from app.services.daily_quiz_service import adaptive_difficulty
from app.services.dashboard_service import submitted_assessments, summarize_weak_subtopics

_EMAIL = r"[\w.+%'-]+@[\w.-]+\.[a-z]{2,}"
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_COMMON_WORDS = {
    "about", "answer", "could", "does", "explain", "help", "learn", "learning", "more",
    "please", "question", "redacted", "review", "should", "study", "that", "this", "what", "when",
    "where", "which", "with", "would",
}


def _terms(text: str) -> set[str]:
    return {term for term in re.findall(r"[^\W_]{3,}", text.casefold()) if term not in _COMMON_WORDS}


def _redactor(student: Student) -> Callable[[str], str]:
    identifiers = sorted(
        (value.strip() for value in (student.name, student.email, student.id) if value and value.strip()),
        key=len, reverse=True,
    )
    exact = [rf"(?<!\w){re.escape(value)}(?!\w)" for value in identifiers]
    pattern = re.compile("|".join([_EMAIL, _UUID, *exact]), re.IGNORECASE)
    return lambda text: pattern.sub("[redacted]", text)


class StudentState:
    """Read educational context using the authenticated student's identity."""

    def __init__(self, db: Session, student: Student):
        self._db = db
        self._student = student
        self._student_id = student.id
        self.redact = _redactor(student)

    def learning_preferences(self, question: str) -> LearningPreferences:
        terms = _terms(question)
        level = self.redact(self._student.educational_level or "").strip()[:120]
        interests = [
            clipped for item in self._student.interests or []
            if (clipped := self.redact(item).strip()[:80]) and terms & _terms(clipped)
        ][:3]
        goals = re.split(r"[\n;]+|(?<=[.!?])\s+", self.redact(self._student.learning_goals or ""))
        goal = next((piece.strip()[:240] for piece in goals if terms & _terms(piece)), None)
        difficulty = self._student.preferred_difficulty
        return LearningPreferences(
            educational_level=level or None, interests=interests, learning_goal=goal,
            preferred_difficulty=difficulty if difficulty in {"easy", "medium", "hard"} else None,
        )

    def _history(self, conversation: TutorConversation) -> list[MemoryTurn]:
        if conversation.student_id != self._student_id:
            raise LookupError("Conversation not found.")
        messages = get_recent_messages(self._db, self._student_id, conversation.id, limit=10)
        history = []
        remaining = 6_000
        for message in reversed(messages):
            if remaining <= 0:
                break
            if message.role not in {"user", "assistant"}:
                continue
            content = self.redact(message.content).strip()[:min(1_000, remaining)]
            if content:
                history.append(MemoryTurn(role=message.role, content=content))
                remaining -= len(content)
        return list(reversed(history))

    def tutor(self, conversation: TutorConversation, question: str) -> TutorContext | RagContext:
        history = self._history(conversation)
        preferences = self.learning_preferences(question)
        if conversation.document_ids:
            return RagContext(preferences=preferences, history=history, document_ids=frozenset(conversation.document_ids))
        assessment = self.assessment(question)
        return TutorContext(preferences=preferences, history=history, weak_subtopics=assessment.weak_subtopics)

    def assessment(self, topic: str) -> AssessmentContext:
        terms = _terms(topic)
        if not terms:
            return AssessmentContext()
        query = submitted_assessments(
            self._student_id, Assessment.topic, AssessmentResult.accuracy, AssessmentResult.subtopic_accuracy,
        ).order_by(AssessmentResult.submitted_at.desc(), Assessment.id).limit(12)
        performance = []
        relevant_scores = []
        for title, accuracy, scores in self._db.execute(query):
            safe_title = self.redact(title)[:160]
            topic_matches = bool(terms & _terms(safe_title))
            if topic_matches and len(performance) < 3:
                performance.append(TopicPerformance(topic=safe_title, accuracy=accuracy))
            for score in scores:
                subtopic = self.redact(score["subtopic"])[:120]
                if topic_matches or terms & _terms(subtopic):
                    relevant_scores.append({**score, "subtopic": subtopic})
        weakest = summarize_weak_subtopics([relevant_scores], limit=4)
        return AssessmentContext(recent_performance=performance, weak_subtopics=[row.subtopic for row in weakest])

    def daily_quiz(self, challenge: DailyQuizChallenge) -> DailyQuizContext:
        if challenge.student_id != self._student_id:
            raise LookupError("Challenge not found")
        owned_quizzes = (
            select(DailyQuiz).select_from(DailyQuiz)
            .join(DailyQuizChallenge, DailyQuizChallenge.id == DailyQuiz.challenge_id)
            .where(DailyQuiz.challenge_id == challenge.id, DailyQuizChallenge.student_id == self._student_id)
            .order_by(DailyQuiz.quiz_date.desc())
        )
        score_query = (
            owned_quizzes.join(DailyQuizSubmission, DailyQuizSubmission.quiz_id == DailyQuiz.id)
            .with_only_columns(DailyQuizSubmission.accuracy).limit(3)
        )
        recent_accuracy = list(reversed(self._db.scalars(score_query).all()))
        sets = self._db.scalars(owned_quizzes.with_only_columns(DailyQuiz.questions).limit(5))
        prior_questions = [row["question_text"] for questions in sets for row in questions][:30]
        return DailyQuizContext(
            recent_accuracy=recent_accuracy, difficulty=adaptive_difficulty(challenge.difficulty, recent_accuracy),
            prior_questions=prior_questions,
        )
