from sqlalchemy import and_, case, func, literal, select, union_all
from sqlalchemy.orm import Session

from app.course_models import CourseTopic, LearningCourse, TopicProgress
from app.models import Assessment, AssessmentResult
from app.services.daily_quiz_service import as_utc
from app.topic_models import TopicAssessment, TopicLesson
from app.topic_schemas import ActiveCourseProgress, DashboardLearning, TopicActivity


def dashboard_learning(db: Session, student_id: str) -> DashboardLearning:
    owned = (LearningCourse.student_id == student_id, LearningCourse.status.in_(("active", "archived")))
    completion = and_(TopicProgress.status == "completed", CourseTopic.required.is_(True))
    totals = select(
        LearningCourse.id.label("course_id"), LearningCourse.title, LearningCourse.updated_at,
        func.sum(case((CourseTopic.required.is_(True), 1), else_=0)).label("required_topics"),
        func.sum(case((completion, 1), else_=0)).label("completed"),
    ).join(CourseTopic, CourseTopic.course_id == LearningCourse.id).outerjoin(
        TopicProgress, and_(TopicProgress.course_id == CourseTopic.course_id, TopicProgress.topic_id == CourseTopic.id),
    ).where(
        LearningCourse.student_id == student_id, LearningCourse.status == "active", CourseTopic.kind == "topic",
    ).group_by(LearningCourse.id, LearningCourse.title, LearningCourse.updated_at).subquery()
    incomplete = totals.c.completed < totals.c.required_topics
    active_count = db.scalar(select(func.count()).select_from(totals).where(incomplete))
    courses = db.execute(
        select(totals).where(incomplete).order_by(totals.c.updated_at.desc(), totals.c.course_id).limit(8)
    )
    completed_topics = db.scalar(
        select(func.count()).select_from(TopicProgress)
        .join(CourseTopic, and_(CourseTopic.course_id == TopicProgress.course_id, CourseTopic.id == TopicProgress.topic_id))
        .join(LearningCourse, LearningCourse.id == CourseTopic.course_id)
        .where(*owned, CourseTopic.kind == "topic", TopicProgress.status == "completed")
    )

    def activity(kind: str, timestamp, record):
        return select(
            LearningCourse.id.label("course_id"), LearningCourse.title.label("course_title"),
            CourseTopic.id.label("topic_id"), CourseTopic.title.label("topic_title"),
            literal(kind).label("kind"), timestamp.label("occurred_at"),
        ).select_from(LearningCourse).join(CourseTopic, CourseTopic.course_id == LearningCourse.id).join(
            record, and_(record.course_id == CourseTopic.course_id, record.topic_id == CourseTopic.id),
        ).where(*owned, CourseTopic.kind == "topic")

    events = union_all(
        activity("lesson_generated", TopicLesson.generated_at, TopicLesson).where(TopicLesson.generated_at.is_not(None)),
        activity("topic_progress", TopicProgress.updated_at, TopicProgress),
        activity("assessment_submitted", AssessmentResult.submitted_at, TopicAssessment)
        .join(Assessment, Assessment.id == TopicAssessment.assessment_id)
        .join(AssessmentResult, AssessmentResult.assessment_id == Assessment.id).where(Assessment.student_id == student_id),
    ).subquery()
    recent = db.execute(select(events).order_by(
        events.c.occurred_at.desc(), events.c.course_id, events.c.topic_id, events.c.kind,
    ).limit(8)).mappings()
    return DashboardLearning(
        active_course_count=active_count, completed_topics=completed_topics,
        courses=[
            ActiveCourseProgress(
                course_id=row.course_id, title=row.title, required_topics=row.required_topics,
                completed_required_topics=row.completed, percentage=round(100 * row.completed / row.required_topics, 2),
            )
            for row in courses
        ],
        recent_activity=[TopicActivity(**{**row, "occurred_at": as_utc(row["occurred_at"])}) for row in recent],
    )
