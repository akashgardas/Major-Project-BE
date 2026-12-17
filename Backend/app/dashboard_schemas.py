from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel

from app.assessment_schemas import SubtopicAccuracyResponse
from app.daily_quiz_schemas import ChallengeResponse
from app.services.daily_quiz_service import as_utc
from app.services.question_generation import Difficulty


UtcDateTime = Annotated[datetime, AfterValidator(as_utc)]


class TodayDailyQuiz(BaseModel):
    challenge_id: str
    quiz_id: str | None
    quiz_date: date
    completed: bool


class DashboardSummary(BaseModel):
    completed_assessments: int
    average_assessment_percentage: float | None
    completed_daily_quizzes: int
    current_daily_quiz_streak: int
    longest_daily_quiz_streak: int
    daily_quiz_accuracy: float | None
    active_challenge: ChallengeResponse | None
    today_daily_quiz: TodayDailyQuiz | None
    uploaded_documents: int
    tutor_conversations: int


class DashboardActivity(BaseModel):
    type: Literal["assessment_completed", "daily_quiz_completed", "document_uploaded", "tutor_conversation"]
    id: str
    title: str
    occurred_at: UtcDateTime
    challenge_id: str | None


class AssessmentPerformance(BaseModel):
    id: str
    topic: str
    difficulty: Difficulty
    question_count: int
    correct_count: int
    accuracy: float
    submitted_at: UtcDateTime


class DashboardPerformance(BaseModel):
    assessments: list[AssessmentPerformance]
    weak_subtopics: list[SubtopicAccuracyResponse]
