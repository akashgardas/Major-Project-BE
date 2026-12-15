import re

from app.orchestration.planner_schemas import CreateWorkflowRequest, PlanStep, ToolName, WorkflowKind, WorkflowResult
from app.orchestration.student_context import AssessmentContext
from app.orchestration.tool_registry import AssessmentEvidence, ChallengeRecommendation, ContextOutput, TOOLS

_INTENTS = (
    (WorkflowKind.PERSONALIZED, r"\b(?:action plan|study plan|learning plan|personalized plan|personalised plan)\b"),
    (WorkflowKind.WEAKNESS, r"\b(?:weak(?:ness(?:es)?| points| topics| subtopics)?|knowledge gaps|struggle)\b"),
    (WorkflowKind.DAILY, r"\b(?:daily\s+(?:quiz(?:zes)?|challenge|practice)|quiz challenge)\b"),
    (WorkflowKind.DIAGNOSTIC, r"\b(?:diagnos\w*|assessment|test my knowledge|quiz me)\b"),
    (WorkflowKind.IMPROVE, r"\b(?:improv\w*|practi[cs]\w*|strengthen|revise|revision|review|get better)\b"),
)
_EXPLAIN = re.compile(r"^(?:please\s+)?(?:explain|understand|teach me|what (?:is|are))\s+", re.IGNORECASE)
_DIRECT_TOPIC = re.compile(
    r"^(?:please\s+)?(?:explain|understand|learn|teach me|what is|what are|practice|practise|review|"
    r"improve(?:\s+(?:my understanding of|my knowledge of|in|at))?)\s+(.+)$",
    re.IGNORECASE,
)
_TOPIC_CLAUSE = re.compile(r"\b(?:on|about|in|of|with|for)\s+(.+)$", re.IGNORECASE)


def classify(request: CreateWorkflowRequest) -> tuple[WorkflowKind, str]:
    objective = request.objective
    kind = request.workflow_type or (WorkflowKind.UNDERSTAND if _EXPLAIN.match(objective) else next(
        (kind for kind, pattern in _INTENTS if re.search(pattern, objective, re.IGNORECASE)),
        WorkflowKind.UNDERSTAND,
    ))
    if request.topic:
        return kind, request.topic
    match = _DIRECT_TOPIC.match(objective) or _TOPIC_CLAUSE.search(objective)
    candidate = match[1] if match else objective
    return kind, candidate.rstrip(" ?.").strip()[:300] or objective[:300]


def add_step(result: WorkflowResult, name: ToolName, **arguments) -> PlanStep:
    spec = TOOLS[name]
    step = PlanStep(
        id=name, description=spec.description, permission=spec.permission, status="planned",
        arguments=spec.input_model.model_validate(arguments).model_dump(mode="json"),
    )
    result.plan.append(step)
    return step


def initial_plan(result: WorkflowResult, request: CreateWorkflowRequest) -> None:
    add_step(result, ToolName.CONTEXT, topic=result.topic, conversation_id=request.conversation_id)
    add_step(result, ToolName.PERFORMANCE, topic=result.topic)
    if result.workflow_type in {WorkflowKind.UNDERSTAND, WorkflowKind.IMPROVE}:
        if request.document_ids:
            add_step(result, ToolName.RETRIEVE, topic=result.topic, document_ids=request.document_ids)
        add_step(result, ToolName.EXPLAIN, topic=result.topic, objective=result.objective,
                 conversation_id=request.conversation_id)


def find_step(result: WorkflowResult, name: ToolName) -> PlanStep | None:
    return next((step for step in result.plan if step.id == name), None)


def approval_step(result: WorkflowResult, name: ToolName, **arguments) -> None:
    step = add_step(result, name, **arguments)
    step.status = "awaiting_approval"
    result.current_step = step.id
    result.status = "awaiting_approval"
    result.pending_approvals = [step.id]


def select_next_step(result: WorkflowResult) -> None:
    context = ContextOutput.model_validate(find_step(result, ToolName.CONTEXT).result)
    performance = AssessmentContext.model_validate(find_step(result, ToolName.PERFORMANCE).result)
    kind = result.workflow_type
    difficulty = context.preferences.preferred_difficulty or "medium"
    if kind == WorkflowKind.UNDERSTAND:
        result.status = "completed"
        result.recommendations = ["Review the explanation and try describing the concept in your own words."]
        return

    submitted = find_step(result, ToolName.RESULTS)
    accuracy = [item.accuracy for item in performance.recent_performance]
    weak = performance.weak_subtopics
    if submitted:
        evidence = AssessmentEvidence.model_validate(submitted.result)
        accuracy = [evidence.assessment.accuracy]
        weak = evidence.weak_subtopics
    if not submitted and (
        kind == WorkflowKind.DIAGNOSTIC
        or (kind in {WorkflowKind.IMPROVE, WorkflowKind.WEAKNESS, WorkflowKind.PERSONALIZED} and not (accuracy or weak))
    ):
        result.recommendations = [
            "Complete the proposed diagnostic to establish a baseline."
            if not (accuracy or weak) else "Use the proposed diagnostic to check your current understanding.",
        ]
        approval_step(result, ToolName.ASSESS, topic=result.topic, difficulty=difficulty, question_count=5)
        return

    if weak:
        result.recommendations = [f"Review {subtopic} and solve a practice problem." for subtopic in weak]
    elif accuracy:
        result.recommendations = ["Review the topic with a new example. Recorded evidence found no missed subtopics."]
    else:
        result.recommendations = ["Start with general practice. There is no recorded performance for this topic."]
    if kind in {WorkflowKind.WEAKNESS, WorkflowKind.DIAGNOSTIC}:
        result.status = "completed"
        return

    add_step(result, ToolName.RECOMMEND, topic=result.topic, difficulty=difficulty,
             observed_accuracy=accuracy, focus_subtopics=weak)


def apply_challenge_recommendation(result: WorkflowResult, recommendation: ChallengeRecommendation) -> None:
    if recommendation.active_challenge_id:
        result.recommendations.append("Finish or cancel your active challenge before starting a new one.")
        result.status = "completed"
    else:
        result.recommendations.append("Practice daily and review missed questions after each submission.")
        approval_step(result, ToolName.CHALLENGE, **recommendation.proposed_challenge.model_dump())
