from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

ProviderName = Literal["gemini", "groq"]


class TaskType(StrEnum):
    TUTOR_EXPLANATION = "tutor_explanation"
    RAG_RESPONSE = "rag_response"
    QUERY_REWRITE = "query_rewrite"
    ASSESSMENT_GENERATION = "assessment_generation"
    DAILY_QUIZ_GENERATION = "daily_quiz_generation"
    ROADMAP_GENERATION = "roadmap_generation"
    TOPIC_LESSON = "topic_lesson"
    RESPONSE_JUDGMENT = "response_judgment"


class Capability(StrEnum):
    TEXT = "text"
    CONVERSATION = "conversation"


@dataclass(frozen=True)
class TaskPolicy:
    provider_order: tuple[ProviderName, ...]
    capabilities: frozenset[Capability]
    requires_json: bool = False


_TEXT = frozenset({Capability.TEXT})
_CONVERSATION = _TEXT | {Capability.CONVERSATION}

TASK_POLICIES = {
    TaskType.TUTOR_EXPLANATION: TaskPolicy(("gemini", "groq"), _CONVERSATION),
    TaskType.RAG_RESPONSE: TaskPolicy(("gemini", "groq"), _CONVERSATION),
    TaskType.QUERY_REWRITE: TaskPolicy(("groq", "gemini"), _CONVERSATION),
    TaskType.ASSESSMENT_GENERATION: TaskPolicy(("gemini", "groq"), _TEXT, requires_json=True),
    TaskType.DAILY_QUIZ_GENERATION: TaskPolicy(("groq", "gemini"), _TEXT, requires_json=True),
    TaskType.ROADMAP_GENERATION: TaskPolicy(("gemini", "groq"), _TEXT, requires_json=True),
    TaskType.TOPIC_LESSON: TaskPolicy(("gemini", "groq"), _TEXT, requires_json=True),
    TaskType.RESPONSE_JUDGMENT: TaskPolicy(("gemini", "groq"), _TEXT, requires_json=True),
}
