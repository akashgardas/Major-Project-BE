from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from app.api.auth import get_current_student
from app.core.database import get_db
from app.course_schemas import (
    CoursePreferences, CourseProgress, CourseResponse, CourseUpdate, NodeId, RoadmapResponse,
    TopicProgressUpdate, TopicResponse,
)
from app.models import Student
from app.rosetta.handler import GenerationError
from app.services.course_service import CourseConflict, CourseNotFound, CourseService


class CourseRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except CourseNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except CourseConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            except GenerationError:
                raise HTTPException(status_code=502, detail="Could not generate a valid roadmap") from None

        return handle


router = APIRouter(prefix="/courses", tags=["Courses"], route_class=CourseRoute)


def courses_for_student(
    db: Annotated[Session, Depends(get_db)], student: Annotated[Student, Depends(get_current_student)],
) -> CourseService:
    return CourseService(db, student)


StudentCourses = Annotated[CourseService, Depends(courses_for_student)]
IdempotencyKey = Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")]


@router.post("", response_model=CourseResponse, status_code=201)
def create_course(payload: CoursePreferences, courses: StudentCourses, idempotency_key: IdempotencyKey):
    return courses.create(payload, idempotency_key)


@router.get("", response_model=list[CourseResponse])
def list_courses(
    courses: StudentCourses, limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    return courses.list_courses(limit, offset)


@router.get("/{course_id}", response_model=CourseResponse)
def get_course(course_id: UUID, courses: StudentCourses):
    return courses.get(str(course_id))


@router.patch("/{course_id}", response_model=CourseResponse)
def update_course(course_id: UUID, payload: CourseUpdate, courses: StudentCourses):
    return courses.update(str(course_id), payload)


@router.get("/{course_id}/roadmap", response_model=RoadmapResponse)
def get_roadmap(course_id: UUID, courses: StudentCourses):
    return courses.roadmap(str(course_id))


@router.get("/{course_id}/topics/{topic_id}", response_model=TopicResponse)
def get_topic(course_id: UUID, topic_id: NodeId, courses: StudentCourses):
    return courses.topic(str(course_id), topic_id)


@router.put("/{course_id}/topics/{topic_id}/progress", response_model=TopicResponse)
def update_topic_progress(course_id: UUID, topic_id: NodeId, payload: TopicProgressUpdate, courses: StudentCourses):
    return courses.set_progress(str(course_id), topic_id, payload.status)


@router.get("/{course_id}/progress", response_model=CourseProgress)
def get_progress(course_id: UUID, courses: StudentCourses):
    return courses.progress(str(course_id))


@router.post("/{course_id}/archive", response_model=CourseResponse)
def archive_course(course_id: UUID, courses: StudentCourses):
    return courses.set_status(str(course_id), "archived")


@router.post("/{course_id}/resume", response_model=CourseResponse)
def resume_course(course_id: UUID, courses: StudentCourses):
    return courses.set_status(str(course_id), "active")
