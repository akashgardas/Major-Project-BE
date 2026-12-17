from collections import defaultdict
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import and_, insert, select
from sqlalchemy.orm import Session

from app.course_models import CourseTopic, LearningCourse, TopicPrerequisite, TopicProgress
from app.course_schemas import (
    CoursePreferences, CourseProgress, CourseResponse, CourseStatus, CourseUpdate, GeneratedRoadmap,
    RoadmapEdge, RoadmapResponse, TopicResponse, TopicStatus,
)
from app.models import Student
from app.orchestration.planner import Planner
from app.services.daily_quiz_service import as_utc, student_transaction

_GENERATION_LEASE = timedelta(minutes=2)


class CourseNotFound(LookupError):
    pass


class CourseConflict(ValueError):
    pass


def _summary(course: LearningCourse) -> CourseResponse:
    return CourseResponse(
        **{field: getattr(course, field) for field in CoursePreferences.model_fields},
        id=course.id,
        status=course.status,
        created_at=as_utc(course.created_at),
        updated_at=as_utc(course.updated_at),
    )


def _edges(nodes: list[TopicResponse]) -> list[RoadmapEdge]:
    edges = []
    for node in nodes:
        relationships = [("prerequisite", source) for source in node.prerequisite_ids]
        if node.parent_id is not None:
            relationships.insert(0, ("hierarchy", node.parent_id))
        edges.extend(
            RoadmapEdge(id=f"{kind}:{source}:{node.id}", kind=kind, source=source, target=node.id)
            for kind, source in relationships
        )
    return edges


class CourseService:
    def __init__(self, db: Session, student: Student):
        self.db = db
        self.student_id = student.id
        self.planner = Planner(db, student)

    def _owned_courses(self):
        return select(LearningCourse).where(
            LearningCourse.student_id == self.student_id,
            LearningCourse.status.in_(("active", "archived")),
        )

    def _owned(self, course_id: str) -> LearningCourse:
        course = self.db.scalar(self._owned_courses().where(LearningCourse.id == course_id))
        if course is None:
            raise CourseNotFound("Course not found")
        return course

    def list_courses(self, limit: int, offset: int) -> list[CourseResponse]:
        rows = self.db.scalars(
            self._owned_courses().order_by(LearningCourse.created_at.desc(), LearningCourse.id.desc())
            .limit(limit).offset(offset)
        )
        return [_summary(course) for course in rows]

    def get(self, course_id: str) -> CourseResponse:
        return _summary(self._owned(course_id))

    def _submission(self, key: str):
        return self.db.scalar(select(LearningCourse).where(
            LearningCourse.student_id == self.student_id, LearningCourse.idempotency_key == key,
        ))

    def create(self, preferences: CoursePreferences, key: str) -> CourseResponse:
        digest = sha256(preferences.model_dump_json().encode()).hexdigest()
        token = str(uuid4())
        with student_transaction(self.db, self.student_id) as now:
            course = self._submission(key)
            if course is None:
                course = LearningCourse(
                    **preferences.model_dump(), id=str(uuid4()), student_id=self.student_id,
                    idempotency_key=key, request_hash=digest, status="generating",
                    created_at=now, updated_at=now,
                )
                self.db.add(course)
            elif course.request_hash != digest:
                raise CourseConflict("Idempotency key was used with different course preferences")
            elif course.status != "generating":
                return _summary(course)
            elif course.generation_until is not None and as_utc(course.generation_until) > now:
                raise CourseConflict("Course generation is already in progress. Retry with the same key.")
            course.generation_token = token
            course.generation_until = now + _GENERATION_LEASE
            course_id = course.id

        try:
            graph = self.planner.prepare_roadmap(preferences)
            with student_transaction(self.db, self.student_id) as now:
                course = self._submission(key)
                if course.generation_token != token:
                    raise CourseConflict("Course generation moved to another request. Retry with the same key.")
                self._store_graph(course_id, graph)
                course.status = "active"
                course.created_at = course.updated_at = now
                course.generation_token = course.generation_until = None
                return _summary(course)
        except Exception:
            # The graph transaction has rolled back. Release only this worker's reservation.
            with student_transaction(self.db, self.student_id):
                course = self._submission(key)
                if course is not None and course.generation_token == token:
                    course.generation_token = course.generation_until = None
            raise

    def _store_graph(self, course_id: str, graph: GeneratedRoadmap) -> None:
        entries = set(graph.entry_topic_ids)
        nodes = sorted(graph.nodes, key=lambda node: node.order)
        self.db.execute(insert(CourseTopic.__table__), [
            dict(node.model_dump(exclude={"prerequisite_ids"}), course_id=course_id, is_entry=node.id in entries)
            for node in nodes
        ])
        prerequisites = [
            {"course_id": course_id, "topic_id": node.id, "prerequisite_id": source}
            for node in nodes for source in node.prerequisite_ids
        ]
        if prerequisites:
            self.db.execute(insert(TopicPrerequisite.__table__), prerequisites)

    def update(self, course_id: str, preferences: CourseUpdate) -> CourseResponse:
        with student_transaction(self.db, self.student_id) as now:
            course = self._owned(course_id)
            changes = preferences.model_dump(exclude_unset=True)
            if any(getattr(course, field) != value for field, value in changes.items()):
                for field, value in changes.items():
                    setattr(course, field, value)
                course.updated_at = now
            return _summary(course)

    def set_status(self, course_id: str, status: CourseStatus) -> CourseResponse:
        with student_transaction(self.db, self.student_id) as now:
            course = self._owned(course_id)
            if course.status != status:
                course.status = status
                course.updated_at = now
            return _summary(course)

    def _topic_rows(self, course_id: str):
        return self.db.execute(
            select(CourseTopic, TopicProgress)
            .outerjoin(TopicProgress, and_(
                TopicProgress.course_id == CourseTopic.course_id, TopicProgress.topic_id == CourseTopic.id,
            ))
            .where(CourseTopic.course_id == course_id)
            .order_by(CourseTopic.order)
        ).all()

    def _nodes(self, course_id: str) -> list[TopicResponse]:
        prerequisites = defaultdict(list)
        for target, source in self.db.execute(
            select(TopicPrerequisite.topic_id, TopicPrerequisite.prerequisite_id)
            .where(TopicPrerequisite.course_id == course_id)
            .order_by(TopicPrerequisite.prerequisite_id)
        ):
            prerequisites[target].append(source)

        nodes = []
        child_statuses = defaultdict(set)
        for topic, progress in reversed(self._topic_rows(course_id)):
            status = progress.status if progress else "not_started"
            if topic.kind != "topic":
                states = child_statuses[topic.id]
                status = next(iter(states)) if len(states) == 1 else "in_progress"
            if topic.parent_id:
                child_statuses[topic.parent_id].add(status)
            nodes.append(TopicResponse(
                id=topic.id, title=topic.title, description=topic.description, kind=topic.kind,
                parent_id=topic.parent_id, learning_objectives=topic.learning_objectives,
                prerequisite_ids=prerequisites[topic.id], required=topic.required, order=topic.order,
                is_entry=topic.is_entry, status=status,
                progress_updated_at=as_utc(progress.updated_at) if progress else None,
            ))
        return list(reversed(nodes))

    def roadmap(self, course_id: str) -> RoadmapResponse:
        self._owned(course_id)
        nodes = self._nodes(course_id)
        return RoadmapResponse(
            course_id=course_id, nodes=nodes, edges=_edges(nodes),
            entry_topic_ids=[node.id for node in nodes if node.is_entry],
        )

    def topic(self, course_id: str, topic_id: str) -> TopicResponse:
        self._owned(course_id)
        for node in self._nodes(course_id):
            if node.id == topic_id:
                return node
        raise CourseNotFound("Topic not found")

    def progress(self, course_id: str) -> CourseProgress:
        self._owned(course_id)
        required = [progress for topic, progress in self._topic_rows(course_id) if topic.kind == "topic" and topic.required]
        completed = sum(progress is not None and progress.status == "completed" for progress in required)
        return CourseProgress(
            course_id=course_id, required_topics=len(required), completed_required_topics=completed,
            percentage=round(100 * completed / len(required), 2) if required else 0.0,
        )

    def set_progress(self, course_id: str, topic_id: str, status: TopicStatus) -> TopicResponse:
        with student_transaction(self.db, self.student_id) as now:
            course = self._owned(course_id)
            node = self.topic(course_id, topic_id)
            if course.status == "archived":
                raise CourseConflict("Resume this course before updating progress")
            if node.kind != "topic":
                raise CourseConflict("Grouping nodes derive their status from their children")
            if node.status != status:
                progress = self.db.get(TopicProgress, (course_id, topic_id))
                if progress is None:
                    self.db.add(TopicProgress(course_id=course_id, topic_id=topic_id, status=status, updated_at=now))
                else:
                    progress.status = status
                    progress.updated_at = now
                node.status = status
                node.progress_updated_at = now
            return node
