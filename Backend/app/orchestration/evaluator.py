import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from app.course_schemas import MAX_ROADMAP_RESPONSE_CHARS
from app.lesson_schemas import MAX_LESSON_RESPONSE_CHARS
from app.orchestration.tasks import TaskType
from app.rosetta.schemas import GenerationRequest, GenerationResponse

T = TypeVar("T")
_QUIZZES = {TaskType.ASSESSMENT_GENERATION, TaskType.DAILY_QUIZ_GENERATION}
_TUTOR = {TaskType.TUTOR_EXPLANATION, TaskType.RAG_RESPONSE}
_REFUSAL = re.compile(
    r"^(?:i(?:['’]m| am) sorry[,.]?\s*|sorry[,.]?\s*)?"
    r"(?:i (?:can(?:not|['’]t)|won['’]t|will not|must decline|am unable to)|"
    r"i(?:['’]m| am) unable to)\s+(?:help|assist|provide|comply|answer|fulfill|fulfil|respond|rewrite|generate|create)\b",
    re.IGNORECASE,
)
_INSUFFICIENT = re.compile(
    r"\b(?:insufficient|not enough|no relevant)\b.{0,45}\b(?:context|information|material|evidence|documents?)\b"
    r"|\b(?:context|material|documents?|sources?|passage)\b.{0,45}\b"
    r"(?:does not|do not|doesn['’]t|don['’]t|did not|cannot|can['’]t|insufficient|lacks?|not enough)\b"
    r"|\b(?:can['’]t|cannot|couldn['’]t|could not)\s+(?:find|determine|infer)\b.{0,80}"
    r"\b(?:context|material|documents?|sources?|passage)\b",
    re.IGNORECASE | re.DOTALL,
)
_CITATIONS = re.compile(r"\[\s*(\d+(?:\s*,\s*\d+)*)\s*\]")
_STOP_WORDS = {"what", "which", "that", "this", "with", "about", "does", "could", "would", "explain", "please"}
_LIMITATIONS = (
    "Structural checks and term overlap do not establish relevance, factual correctness or claim-level grounding.",
)


@dataclass(frozen=True)
class EvaluationContext:
    question: str = ""
    source_ids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class EvaluationResult:
    accepted: bool
    checks: tuple[str, ...]
    failures: tuple[str, ...] = ()
    retry_eligible: bool = False
    quality_score: float | None = None
    method: str = "local structural checks"
    limitations: tuple[str, ...] = _LIMITATIONS
    disposition: Literal["answer", "refusal", "insufficient_context"] = "answer"
    judge_status: Literal["not_used", "completed", "unavailable"] = "not_used"


def unwrap_json(text: str) -> str:
    text = text.strip()
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].lower() in {"```json", "```"} and lines[-1] == "```":
        return "\n".join(lines[1:-1])
    return text


def _invalid_json_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant")


def _terms(text: str) -> set[str]:
    return {word for word in re.findall(r"[^\W\d_]{4,}", text.casefold()) if word not in _STOP_WORDS}


def evaluate_response(
    task: TaskType,
    request: GenerationRequest,
    response: GenerationResponse,
    *,
    context: EvaluationContext = EvaluationContext(),
    parse: Callable[[str], T] | None = None,
) -> tuple[EvaluationResult, T | None]:
    checks = ["termination", "nonempty text"]
    text = response.text.strip()

    def reject(reason: str, *, retry: bool = True) -> tuple[EvaluationResult, None]:
        return EvaluationResult(False, tuple(checks), (reason,), retry), None

    if response.finish_reason in {"refusal", "content_filter"} or _REFUSAL.match(text):
        accepted = task in _TUTOR and bool(text) and response.finish_reason in {"stop", "refusal"}
        # A visible Tutor refusal is a legitimate response. A safety block is terminal.
        return EvaluationResult(
            accepted, (*checks, "refusal"), () if accepted else ("safety_refusal",), disposition="refusal",
        ), None
    if response.finish_reason != "stop":
        return reject("incomplete_response", retry=response.finish_reason in {"length", "error"})
    if not text:
        return reject("empty_response")

    parsed = None
    checks.append("output format")
    if task in _QUIZZES and request.response_format != "json_object":
        return reject("quiz_requires_json", retry=False)
    if task == TaskType.ROADMAP_GENERATION:
        if request.response_format != "json_object" or parse is None:
            return reject("roadmap_validator_required", retry=False)
        if len(text) > MAX_ROADMAP_RESPONSE_CHARS:
            return reject("invalid_roadmap")
    if task == TaskType.TOPIC_LESSON:
        if request.response_format != "json_object" or parse is None:
            return reject("lesson_validator_required", retry=False)
        if len(text) > MAX_LESSON_RESPONSE_CHARS:
            return reject("invalid_lesson")
    if request.response_format == "json_object":
        checks.append("valid JSON object")
        try:
            payload = json.loads(unwrap_json(text), parse_constant=_invalid_json_constant)
            if not isinstance(payload, dict):
                return reject("invalid_json")
        except (ValueError, RecursionError):
            return reject("invalid_json")
        refusal = payload.get("refusal")
        if isinstance(refusal, str) and refusal.strip():
            return EvaluationResult(
                False, (*checks, "refusal"), ("safety_refusal",), disposition="refusal",
            ), None
    if task in _QUIZZES:
        checks.append("shared question set validator")
        if parse is None:
            return reject("quiz_validator_missing", retry=False)
        try:
            parsed = parse(text)
        except ValueError:
            return reject("invalid_question_set")
    if task == TaskType.ROADMAP_GENERATION:
        checks.append("curriculum graph validator")
        try:
            parsed = parse(text)
        except ValueError:
            return reject("invalid_roadmap")
    if task == TaskType.TOPIC_LESSON:
        checks.append("structured lesson validator")
        try:
            parsed = parse(text)
        except ValueError:
            return reject("invalid_lesson")

    if context.question:
        overlap = _terms(context.question) & _terms(text)
        checks.append("topic overlap found" if overlap else "topic overlap inconclusive")
    if task == TaskType.QUERY_REWRITE:
        checks.append("standalone search query format")
        if len(text) > 2000 or "\n" in text or text.startswith(("{", "[", "```")):
            return reject("invalid_search_query")
    if task == TaskType.RAG_RESPONSE:
        checks.append("citation references")
        references = [number.strip() for match in _CITATIONS.findall(text) for number in match.split(",")]
        if any(len(number) > 8 for number in references):
            return reject("invalid_citation")
        citations = {int(number) for number in references}
        if citations - context.source_ids:
            return reject("invalid_citation")
        if not citations:
            checks.append("insufficient context statement")
            abstention = _INSUFFICIENT.search(text[:350])
            if abstention and abstention.start() <= 80:
                return EvaluationResult(True, tuple(checks), disposition="insufficient_context"), None
            return reject("missing_citation")

    return EvaluationResult(True, tuple(checks)), parsed
