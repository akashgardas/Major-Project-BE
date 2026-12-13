from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.auth import get_current_student
from app.core.database import get_db
from app.models import Student
from app.profile_schemas import StudentProfile, UpdateStudentProfile


router = APIRouter(prefix="/students", tags=["Students"])
CurrentStudent = Annotated[Student, Depends(get_current_student)]
Database = Annotated[Session, Depends(get_db)]


@router.get("/me", response_model=StudentProfile)
def get_student_profile(student: CurrentStudent):
    return student


@router.patch("/me", response_model=StudentProfile)
def update_student_profile(payload: UpdateStudentProfile, student: CurrentStudent, db: Database):
    changes = payload.model_dump(exclude_unset=True)
    if changes:
        for field, value in changes.items():
            setattr(student, field, value)
        db.commit()
    return student
