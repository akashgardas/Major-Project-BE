from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.auth import get_current_student
from app.core.database import get_db
from app.dashboard_schemas import DashboardActivity, DashboardPerformance, DashboardSummary
from app.models import Student
from app.services.dashboard_service import assessment_performance, dashboard_summary, recent_activity


router = APIRouter(prefix="/dashboard", tags=["Dashboard"])
CurrentStudent = Annotated[Student, Depends(get_current_student)]
Database = Annotated[Session, Depends(get_db)]
HistoryLimit = Annotated[int, Query(ge=1, le=100)]


@router.get("/summary", response_model=DashboardSummary)
def get_summary(student: CurrentStudent, db: Database):
    return dashboard_summary(db, student.id)


@router.get("/activity", response_model=list[DashboardActivity])
def get_activity(student: CurrentStudent, db: Database, limit: HistoryLimit = 20):
    return recent_activity(db, student.id, limit)


@router.get("/performance", response_model=DashboardPerformance)
def get_performance(student: CurrentStudent, db: Database, limit: HistoryLimit = 20):
    return assessment_performance(db, student.id, limit)
