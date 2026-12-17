from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.api.auth import get_current_student
from app.core.database import get_db
from app.models import Student
from app.orchestration.planner import Planner, PlannerConflict, PlannerNotFound
from app.orchestration.planner_schemas import ApproveActionRequest, CreateWorkflowRequest, ToolName, WorkflowResult


class PlannerRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except PlannerNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except PlannerConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None

        return handle


router = APIRouter(prefix="/planner/workflows", tags=["Planner"], route_class=PlannerRoute)


def planner_for_student(
    db: Annotated[Session, Depends(get_db)], student: Annotated[Student, Depends(get_current_student)],
) -> Planner:
    return Planner(db, student)


StudentPlanner = Annotated[Planner, Depends(planner_for_student)]


@router.post("", response_model=WorkflowResult, status_code=201)
def create_workflow(payload: CreateWorkflowRequest, planner: StudentPlanner):
    return planner.create(payload)


@router.get("/{workflow_id}", response_model=WorkflowResult)
def workflow_status(workflow_id: UUID, planner: StudentPlanner):
    return planner.status(workflow_id)


@router.post("/{workflow_id}/approve", response_model=WorkflowResult)
def approve_action(workflow_id: UUID, payload: ApproveActionRequest, planner: StudentPlanner):
    return planner.approve(workflow_id, ToolName(payload.step_id))


@router.post("/{workflow_id}/continue", response_model=WorkflowResult)
def continue_workflow(workflow_id: UUID, planner: StudentPlanner):
    return planner.resume(workflow_id)


@router.post("/{workflow_id}/cancel", response_model=WorkflowResult)
def cancel_workflow(workflow_id: UUID, planner: StudentPlanner):
    return planner.cancel(workflow_id)
