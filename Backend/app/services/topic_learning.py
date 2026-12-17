from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.assessment_schemas import GenerateAssessmentRequest
from app.core.config import settings
from app.daily_quiz_models import DailyQuizChallenge
from app.daily_quiz_schemas import ChallengeSettings, CreateChallengeRequest
from app.lesson_schemas import SavedLesson
from app.models import Assessment, AssessmentResult, Student, TutorConversation
from app.orchestration.planner import Planner
from app.orchestration.student_state import topic_records
from app.schemas import ConversationResponse
from app.services.assessment_service import assessment_response, prepare_assessment, store_assessment, summarize
from app.services.conversation_service import create_conversation
from app.services.course_service import CourseConflict, CourseService
from app.services.daily_quiz_service import as_utc, challenge_response, store_challenge, student_transaction, sync_active_challenge
from app.topic_models import TopicAssessment, TopicChallenge, TopicConversation, TopicLesson
from app.topic_schemas import TopicAssessmentSettings, TopicLearning, TopicMastery, TopicTutorRequest

_LEASE = timedelta(minutes=2)


def _saved_lesson(row: TopicLesson | None):
    if row is not None and row.generated_at is not None:
        return SavedLesson(**row.content, generated_at=as_utc(row.generated_at))
    return None


def _active(course) -> None:
    if course.status != "active":
        raise CourseConflict("Resume this course before starting a new learning activity")


def _reserve(row, now, token: str) -> None:
    if row.generation_until is not None and as_utc(row.generation_until) > now:
        raise CourseConflict("Generation is already running. Retry in a moment.")
    row.generation_token = token
    row.generation_until = now + _LEASE


def _verify_reservation(row, token: str) -> None:
    if row is None or row.generation_token != token:
        raise CourseConflict("Generation moved to another request. Try again.")


def _verify_payload(row, signature: str) -> None:
    if row.request_hash != signature:
        raise CourseConflict("Idempotency key was already used with different settings")


def _topic_label(course, topic) -> str:
    return f"{topic.title} ({course.subject[:135]})" if topic.title != course.subject else topic.title


class TopicLearningService:
    def __init__(self, db: Session, student: Student):
        self.db = db
        self.student = student
        self.student_id = student.id

    def _owned(self, course_id: str, topic_id: str):
        return topic_records(self.db, self.student_id, course_id, topic_id)

    def _release(self, model, key, token: str) -> None:
        with student_transaction(self.db, self.student_id):
            row = self.db.get(model, key)
            if row is not None and row.generation_token == token:
                row.generation_token = row.generation_until = None

    def overview(self, course_id: str, topic_id: str) -> TopicLearning:
        course, _ = self._owned(course_id, topic_id)
        history = select(Assessment, AssessmentResult).join(
            TopicAssessment, TopicAssessment.assessment_id == Assessment.id,
        ).outerjoin(AssessmentResult, AssessmentResult.assessment_id == Assessment.id).where(
            Assessment.student_id == self.student_id, TopicAssessment.course_id == course_id,
            TopicAssessment.topic_id == topic_id,
        )
        attempts = self.db.execute(history.order_by(Assessment.created_at.desc(), Assessment.id.desc()).limit(20)).all()
        threshold = settings.TOPIC_MASTERY_THRESHOLD
        minimum = settings.TOPIC_MASTERY_MIN_QUESTIONS
        latest = self.db.execute(
            history.where(Assessment.question_count >= minimum, AssessmentResult.assessment_id.is_not(None))
            .order_by(AssessmentResult.submitted_at.desc(), Assessment.id.desc()).limit(1)
        ).first()
        evidence = summarize(*latest) if latest else None
        status = "insufficient_evidence"
        if latest:
            status = "mastered" if latest[1].correct_count * 100 >= threshold * latest[0].question_count else "developing"
        return TopicLearning(
            course_id=course.id, course_title=course.title, course_status=course.status,
            topic=CourseService(self.db, self.student).topic(course_id, topic_id),
            lesson=_saved_lesson(self.db.get(TopicLesson, (course_id, topic_id))),
            mastery=TopicMastery(status=status, threshold=threshold, minimum_questions=minimum, evidence=evidence),
            assessments=[summarize(*row) for row in attempts],
        )

    def lesson(self, course_id: str, topic_id: str) -> SavedLesson:
        key = course_id, topic_id
        token = str(uuid4())
        with student_transaction(self.db, self.student_id) as now:
            course, _ = self._owned(*key)
            row = self.db.get(TopicLesson, key)
            saved = _saved_lesson(row)
            if saved is not None:
                return saved
            _active(course)
            if row is None:
                row = TopicLesson(course_id=course_id, topic_id=topic_id)
                self.db.add(row)
            _reserve(row, now, token)

        try:
            content = Planner(self.db, self.student).prepare_lesson(*key)
            with student_transaction(self.db, self.student_id) as now:
                course, _ = self._owned(*key)
                _active(course)
                row = self.db.get(TopicLesson, key)
                _verify_reservation(row, token)
                row.content = content.model_dump()
                row.generated_at = now
                row.generation_token = row.generation_until = None
                return SavedLesson(**row.content, generated_at=now)
        except Exception:
            self._release(TopicLesson, key, token)
            raise

    def assess(self, course_id: str, topic_id: str, prefs: TopicAssessmentSettings, request_key: str):
        key = course_id, topic_id, request_key
        signature = sha256(prefs.model_dump_json().encode()).hexdigest()
        token = str(uuid4())
        with student_transaction(self.db, self.student_id) as now:
            course, topic = self._owned(course_id, topic_id)
            row = self.db.get(TopicAssessment, key)
            if row is not None:
                _verify_payload(row, signature)
                if row.assessment_id:
                    existing = self.db.get(Assessment, row.assessment_id)
                    if existing is None or existing.student_id != self.student_id:
                        raise LookupError("Assessment not found")
                    return assessment_response(self.db, existing, self.db.get(AssessmentResult, existing.id))
            _active(course)
            payload = GenerateAssessmentRequest(
                topic=_topic_label(course, topic), difficulty=prefs.difficulty, question_count=prefs.question_count,
            )
            if row is None:
                row = TopicAssessment(course_id=course_id, topic_id=topic_id, request_key=request_key, request_hash=signature)
                self.db.add(row)
            _reserve(row, now, token)

        try:
            questions = prepare_assessment(self.db, self.student, payload, course_topic_ids=(course_id, topic_id))
            with student_transaction(self.db, self.student_id):
                course, _ = self._owned(course_id, topic_id)
                _active(course)
                row = self.db.get(TopicAssessment, key)
                _verify_reservation(row, token)
                result = store_assessment(self.db, self.student_id, payload, questions)
                row.assessment_id = result.id
                row.generation_token = row.generation_until = None
                return result
        except Exception:
            self._release(TopicAssessment, key, token)
            raise

    def challenge(self, course_id: str, topic_id: str, prefs: ChallengeSettings, request_key: str):
        key = course_id, topic_id, request_key
        signature = sha256(prefs.model_dump_json().encode()).hexdigest()
        with student_transaction(self.db, self.student_id) as now:
            course, topic = self._owned(course_id, topic_id)
            link = self.db.get(TopicChallenge, key)
            if link is not None:
                _verify_payload(link, signature)
                sync_active_challenge(self.db, self.student_id, now)
                challenge = self.db.get(DailyQuizChallenge, link.challenge_id)
                if challenge is None or challenge.student_id != self.student_id:
                    raise LookupError("Challenge not found")
                return challenge_response(self.db, challenge, now)
            _active(course)
            payload = CreateChallengeRequest(topic=_topic_label(course, topic), **prefs.model_dump())
            challenge = store_challenge(self.db, self.student_id, payload, now)
            self.db.add(TopicChallenge(
                course_id=course_id, topic_id=topic_id, request_key=request_key,
                request_hash=signature, challenge_id=challenge.id,
            ))
            return challenge

    def tutor(self, course_id: str, topic_id: str, preferences: TopicTutorRequest) -> ConversationResponse:
        documents = sorted({str(value) for value in preferences.document_ids})
        digest = sha256(",".join(documents).encode()).hexdigest()
        with student_transaction(self.db, self.student_id):
            course, topic = self._owned(course_id, topic_id)
            link = self.db.get(TopicConversation, (course_id, topic_id, digest))
            if link is not None:
                existing = self.db.get(TutorConversation, link.conversation_id)
                if existing is None or existing.student_id != self.student_id:
                    raise LookupError("Tutor conversation not found")
                return ConversationResponse.model_validate(existing)
            _active(course)
            created = create_conversation(self.db, self.student_id, documents, topic.title, commit=False)
            self.db.add(TopicConversation(
                course_id=course_id, topic_id=topic_id, document_hash=digest, conversation_id=created.id,
            ))
            return ConversationResponse.model_validate(created)
