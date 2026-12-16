from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from app.api.auth import get_current_student
from app.api.courses import IdempotencyKey
from app.assessment_schemas import AssessmentResponse
from app.core.database import get_db
from app.course_schemas import NodeId
from app.daily_quiz_schemas import ChallengeResponse, ChallengeSettings
from app.lesson_schemas import SavedLesson
from app.models import Student
from app.rosetta.handler import GenerationError
from app.schemas import ConversationResponse
from app.services.course_service import CourseConflict
from app.services.daily_quiz_service import ActiveChallengeConflict
from app.services.question_generation import QuestionGenerationError
from app.services.topic_dashboard import dashboard_learning
from app.services.topic_learning import TopicLearningService
from app.topic_schemas import DashboardLearning, TopicAssessmentSettings, TopicLearning, TopicTutorRequest


class TopicRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except (CourseConflict, ActiveChallengeConflict) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            except (GenerationError, QuestionGenerationError):
                raise HTTPException(status_code=502, detail="Could not generate learning material. Please try again.") from None

        return handle


router = APIRouter(tags=["Topic learning"], route_class=TopicRoute)
topic_path = "/courses/{course_id}/topics/{topic_id}"
Database = Annotated[Session, Depends(get_db)]
CurrentStudent = Annotated[Student, Depends(get_current_student)]


def service_for_student(db: Database, student: CurrentStudent):
    return TopicLearningService(db, student)


Service = Annotated[TopicLearningService, Depends(service_for_student)]


@router.get(topic_path + "/learning", response_model=TopicLearning)
def get_topic_learning(course_id: UUID, topic_id: NodeId, service: Service):
    return service.overview(str(course_id), topic_id)


@router.post(topic_path + "/lesson", response_model=SavedLesson)
def generate_topic_lesson(course_id: UUID, topic_id: NodeId, service: Service):
    return service.lesson(str(course_id), topic_id)


@router.post(topic_path + "/assessments", response_model=AssessmentResponse, status_code=201)
def create_topic_assessment(
    course_id: UUID, topic_id: NodeId, payload: TopicAssessmentSettings, idempotency_key: IdempotencyKey, service: Service,
):
    return service.assess(str(course_id), topic_id, payload, idempotency_key)


@router.post(topic_path + "/daily-practice", response_model=ChallengeResponse, status_code=201)
def create_topic_challenge(
    course_id: UUID, topic_id: NodeId, payload: ChallengeSettings, idempotency_key: IdempotencyKey, service: Service,
):
    return service.challenge(str(course_id), topic_id, payload, idempotency_key)


@router.post(topic_path + "/tutor", response_model=ConversationResponse)
def open_topic_tutor(course_id: UUID, topic_id: NodeId, payload: TopicTutorRequest, service: Service):
    try:
        return service.tutor(str(course_id), topic_id, payload)
    except CourseConflict:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/dashboard/learning", response_model=DashboardLearning)
def get_dashboard_learning(db: Database, student: CurrentStudent):
    return dashboard_learning(db, student.id)
