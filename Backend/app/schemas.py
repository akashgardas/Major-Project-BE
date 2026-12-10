import re
from typing import Optional
from pydantic import BaseModel, EmailStr, Field, field_validator
from datetime import datetime
from pydantic import BaseModel, ConfigDict
from typing import Any
from uuid import UUID
from pydantic import Field


class RegisterRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("Name must be at least 2 characters long")
        return cleaned

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if not re.search(r"\d", v):
            raise ValueError("Password must contain at least one number")
        if not re.search(r"[^A-Za-z0-9]", v):
            raise ValueError("Password must contain at least one special character")
        return v

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class StudentResponse(BaseModel):
    id: str
    name: str
    email: EmailStr
    model_config = {"from_attributes": True}

class AuthResponse(BaseModel):
    message: str
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    student: StudentResponse

class RefreshTokenRequest(BaseModel):
    refresh_token: Optional[str] = None

class RefreshTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        if not re.search(r"\d", v):
            raise ValueError("Password must contain at least one number")
        if not re.search(r"[^A-Za-z0-9]", v):
            raise ValueError("Password must contain at least one special character")
        return v

class MessageResponse(BaseModel):
    message: str

class ErrorDetail(BaseModel):
    code: str
    message: str

class ErrorResponse(BaseModel):
    error: ErrorDetail



class StudyDocumentResponse(BaseModel):

    model_config = ConfigDict(from_attributes=True)

    id: str
    filename: str
    file_type: str
    file_size: int
    chunk_count: int
    status: str
    created_at: datetime


class DocumentUploadError(BaseModel):
    filename: str
    error: str


class DocumentUploadResponse(BaseModel):
    message: str
    documents: list[StudyDocumentResponse]
    errors: list[DocumentUploadError]


class TutorChatRequest(BaseModel):

    conversation_id: UUID

    question: str = Field(
        min_length=1,
        max_length=2000
    )


class TutorChatResponse(BaseModel):

    conversation_id: str
    document_ids: list[str]
    question: str
    answer: str
    sources: list[dict[str, Any]]


class ConversationCreateRequest(BaseModel):

    document_ids: list[UUID] = Field(
        min_length=1,
        max_length=5
    )

    title: str = Field(
        default="New Conversation",
        max_length=255
    )


class ConversationResponse(BaseModel):

    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    document_ids: list[str]
    created_at: datetime
    updated_at: datetime


class TutorMessageResponse(BaseModel):

    model_config = ConfigDict(from_attributes=True)

    id: str
    conversation_id: str
    role: str
    content: str
    sources: list[dict[str, Any]]
    created_at: datetime