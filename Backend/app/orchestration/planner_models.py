from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, String

from app.core.database import Base


class PlannerWorkflow(Base):
    __tablename__ = "planner_workflows"
    __table_args__ = (Index("ix_planner_workflows_student_expiry", "student_id", "expires_at"),)

    id = Column(String(36), primary_key=True)
    student_id = Column(String(50), ForeignKey("students.id", ondelete="CASCADE"), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    run_until = Column(DateTime(timezone=True), nullable=True)
    snapshot = Column(JSON, nullable=False)
