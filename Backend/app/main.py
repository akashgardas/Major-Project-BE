from contextlib import asynccontextmanager
from logging import getLogger
from typing import List
from uuid import uuid4
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.api.assessments import router as assessments_router
from app.api.auth import router as auth_router
from app.api.courses import router as courses_router
from app.api.dashboard import router as dashboard_router
from app.api.daily_quizzes import router as daily_quizzes_router
from app.api.health import router as health_router
from app.api.planner import router as planner_router
from app.api.students import router as students_router
from app.api.topic_learning import router as topic_learning_router
from app.core.config import settings
from app.core.database import Base, engine
from app.core.profile_migration import migrate_student_profile
from app.core.tutor_message_migration import migrate_tutor_message_order
from app.orchestration.execution_events import request_correlation_id
from app.orchestration.execution_store import ExecutionLog
import app.models  # ensure models are registered
from app.api.tutor import router as tutor_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize database tables on startup
    log_table = ExecutionLog.__table__
    Base.metadata.create_all(bind=engine, tables=[table for table in Base.metadata.sorted_tables if table != log_table])
    migrate_student_profile(engine)
    migrate_tutor_message_order(engine)
    try:
        log_table.create(bind=engine, checkfirst=True)
    except SQLAlchemyError:
        getLogger(__name__).warning("Could not initialize LLM execution monitoring storage")
    yield


app = FastAPI(
    title="Personalized Agentic Learning Platform API",
    description="Authentication and Agentic Learning API for LearnSphere",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)


@app.middleware("http")
async def correlate_generation(request: Request, call_next):
    token = request_correlation_id.set(str(uuid4()))
    try:
        return await call_next(request)
    finally:
        request_correlation_id.reset(token)


# CORS configuration
origins: List[str] = []
if isinstance(settings.CORS_ORIGINS, list):
    origins.extend(settings.CORS_ORIGINS)
else:
    origins.append(str(settings.CORS_ORIGINS))

if settings.FRONTEND_URL and settings.FRONTEND_URL not in origins:
    origins.append(settings.FRONTEND_URL)

# Common development frontend ports
for default_origin in ["http://localhost:5173", "http://localhost:3000", "http://127.0.0.1:5173", "http://127.0.0.1:3000"]:
    if default_origin not in origins:
        origins.append(default_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(HTTPException)
async def custom_http_exception_handler(request: Request, exc: HTTPException):
    code_map = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        409: "CONFLICT",
        422: "UNPROCESSABLE_ENTITY",
        500: "INTERNAL_SERVER_ERROR",
    }
    error_code = code_map.get(exc.status_code, "ERROR")
    message = str(exc.detail) if exc.detail else "An error occurred"

    return JSONResponse(
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
        content={
            "detail": message,
            "error": {
                "code": error_code,
                "message": message,
            },
        },
    )


from fastapi.encoders import jsonable_encoder

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Validation input and context can include passwords, content and account data.
    errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    first_msg = errors[0].get("msg", "Validation error") if errors else "Validation error"
    field = errors[0].get("loc", ["unknown"])[-1] if errors else "field"

    message = f"{field}: {first_msg}" if field != "unknown" else first_msg

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "detail": message,
            "error": {
                "code": "VALIDATION_ERROR",
                "message": message,
                "details": jsonable_encoder(errors),
            },
        },
    )


app.include_router(health_router, prefix="/api/v1")
app.include_router(auth_router, prefix="/api/v1")
app.include_router(courses_router, prefix="/api/v1")
app.include_router(topic_learning_router, prefix="/api/v1")
app.include_router(tutor_router, prefix="/api/v1")
app.include_router(assessments_router, prefix="/api/v1")
app.include_router(daily_quizzes_router, prefix="/api/v1")
app.include_router(students_router, prefix="/api/v1")
app.include_router(dashboard_router, prefix="/api/v1")
app.include_router(planner_router, prefix="/api/v1")

@app.get("/")
def root():
    return {
        "message": "Personalized Learning Platform API",
        "health": "/api/v1/health",
        "docs": "/docs",
        "redoc": "/redoc",
    }

