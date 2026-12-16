from typing import List, Union
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.orchestration.model_performance import MAX_HISTORY_PER_KIND
from app.orchestration.tasks import ProviderName, TaskType

class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite:///./learning_platform.db"
    JWT_SECRET_KEY: str = Field(default="dev-insecure-jwt-secret-key-change-in-production-1234567890", validation_alias="JWT_SECRET")
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    FRONTEND_URL: str = "http://localhost:5173"
    CORS_ORIGINS: Union[List[str], str] = ["http://localhost:5173", "http://localhost:3000", "http://127.0.0.1:5173"]
    
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8001/api/v1/auth/oauth/google/callback"

    GROQ_API_KEY: SecretStr | None = None
    GROQ_MODEL: str | None = None
    LLM_TASK_PROVIDER_ORDER: dict[TaskType, tuple[ProviderName, ...]] = Field(default_factory=dict)
    LLM_MAX_GENERATION_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    LLM_EXECUTION_DEADLINE_SECONDS: float = Field(default=45, gt=0, le=120)
    LLM_JUDGE_ENABLED: bool = False
    TOPIC_MASTERY_THRESHOLD: float = Field(default=80, gt=0, le=100)
    TOPIC_MASTERY_MIN_QUESTIONS: int = Field(default=10, ge=5, le=20)
    LLM_EXECUTION_MONITORING_ENABLED: bool = True
    LLM_PERFORMANCE_ROUTING_ENABLED: bool = False
    LLM_PERFORMANCE_MIN_SAMPLES: int = Field(default=10, ge=2, le=MAX_HISTORY_PER_KIND)
    
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = "noreply@learnsphere.edu"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    @field_validator("LLM_TASK_PROVIDER_ORDER")
    @classmethod
    def validate_provider_order(
        cls, orders: dict[TaskType, tuple[ProviderName, ...]],
    ) -> dict[TaskType, tuple[ProviderName, ...]]:
        if any(not order or len(set(order)) != len(order) for order in orders.values()):
            raise ValueError("Each task needs a nonempty provider order with distinct providers")
        return orders

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v):
        if isinstance(v, str):
            v = v.strip()
            if v.startswith("[") and v.endswith("]"):
                import json
                try:
                    return json.loads(v)
                except Exception:
                    pass
            return [i.strip() for i in v.split(",") if i.strip()]
        return v

settings = Settings()
