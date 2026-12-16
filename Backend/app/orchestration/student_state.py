import re
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.course_models import CourseTopic, LearningCourse
from app.daily_quiz_models import DailyQuiz, DailyQuizChallenge, DailyQuizSubmission
from app.models import Assessment, AssessmentResult, Student, TutorConversation
from app.orchestration.student_context import (
    AssessmentContext, DailyQuizContext, LearningPreferences, MemoryTurn, RagContext,
    TopicLearningContext, TopicPerformance, TutorContext,
)
from app.services.conversation_service import get_recent_messages
from app.services.daily_quiz_service import adaptive_difficulty
from app.services.dashboard_service import submitted_assessments, summarize_weak_subtopics
from app.topic_models import TopicAssessment, TopicChallenge, TopicConversation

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


def topic_records(db: Session, student_id: str, course_id: str, topic_id: str):
    row = db.execute(
        select(LearningCourse, CourseTopic)
        .join(CourseTopic, CourseTopic.course_id == LearningCourse.id)
        .where(LearningCourse.id == course_id, LearningCourse.student_id == student_id,
               LearningCourse.status.in_(("active", "archived")), CourseTopic.id == topic_id,
               CourseTopic.kind == "topic")
    ).one_or_none()
    if row is None:
        raise LookupError("Learning topic not found")
    return row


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
        link = self._db.scalar(select(TopicConversation).where(TopicConversation.conversation_id == conversation.id))
        topic = self.course_topic(link.course_id, link.topic_id) if link else None
        if conversation.document_ids:
            return RagContext(preferences=preferences, history=history, document_ids=frozenset(conversation.document_ids),
                              course_topic=topic)
        assessment = topic.assessment if topic else self.assessment(question)
        return TutorContext(preferences=preferences, history=history, weak_subtopics=assessment.weak_subtopics,
                            course_topic=topic)

    def course_topic(self, course_id: str, topic_id: str) -> TopicLearningContext:
        course, topic = topic_records(self._db, self._student_id, course_id, topic_id)
        evidence = submitted_assessments(
            self._student_id, Assessment.topic, AssessmentResult.accuracy, AssessmentResult.subtopic_accuracy,
        ).join(TopicAssessment, TopicAssessment.assessment_id == Assessment.id).where(
            TopicAssessment.course_id == course_id, TopicAssessment.topic_id == topic_id,
        ).order_by(AssessmentResult.submitted_at.desc(), Assessment.id).limit(3)
        performance, scores = [], []
        for title, accuracy, subtopics in self._db.execute(evidence):
            performance.append(TopicPerformance(topic=self.redact(title)[:160], accuracy=accuracy))
            scores.append(subtopics)
        weakest = summarize_weak_subtopics(scores, limit=4)
        return TopicLearningContext(
            subject=self.redact(course.subject), course_objective=self.redact(course.learning_objective),
            current_level=self.redact(course.current_knowledge_level), target_level=self.redact(course.target_knowledge_level),
            daily_study_minutes=course.daily_study_minutes, topic_title=self.redact(topic.title),
            topic_description=self.redact(topic.description),
            topic_objectives=[self.redact(value) for value in topic.learning_objectives],
            preferences=self.learning_preferences(self.redact(f"{course.subject} {topic.title}")),
            assessment=AssessmentContext(recent_performance=performance,
                                         weak_subtopics=[self.redact(row.subtopic)[:120] for row in weakest]),
        )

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
        link = self._db.scalar(select(TopicChallenge).where(TopicChallenge.challenge_id == challenge.id))
        return DailyQuizContext(
            recent_accuracy=recent_accuracy, difficulty=adaptive_difficulty(challenge.difficulty, recent_accuracy),
            prior_questions=prior_questions,
            course_topic=self.course_topic(link.course_id, link.topic_id) if link else None,
        )
