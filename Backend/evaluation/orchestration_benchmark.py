"""Controlled routing, response evaluation, convergence, and graph trials."""
import json
from dataclasses import replace
from functools import partial
from statistics import mean
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.orchestration.convergence import ConvergenceError, ConvergencePolicy, GenerationBudget, converge
from app.orchestration.evaluator import EvaluationContext, evaluate_response
from app.orchestration.model_performance import ModelPerformance
from app.orchestration.model_registry import build_model_registry
from app.orchestration.router import RoutingError, select_model
from app.orchestration.tasks import TaskType
from app.rosetta.gemini import GeminiProvider
from app.rosetta.groq import GroqProvider
from app.rosetta.handler import GenerationHandler, ProviderError
from app.rosetta.schemas import GenerationOptions, GenerationResponse
from app.services.question_generation import validate_questions
from app.services.roadmap_generation import generate_roadmap, validate_roadmap

from .fixtures import mcqs, prompt, roadmap
from .provider_benchmark import MODELS, WireFixture

REGISTRY = build_model_registry(
    gemini_model=MODELS["gemini"], gemini_configured=True, groq_model=MODELS["groq"], groq_configured=True,
)
QUESTION_PARSER = partial(validate_questions, difficulty="easy", count=5)
STRUCTURED_TASKS = {
    TaskType.ASSESSMENT_GENERATION, TaskType.DAILY_QUIZ_GENERATION, TaskType.ROADMAP_GENERATION,
    TaskType.TOPIC_LESSON, TaskType.RESPONSE_JUDGMENT,
}


def elapsed(start):
    return (perf_counter_ns() - start) / 1e6


def routing_trials(data):
    for row in data["routing"]:
        task = TaskType(row["task"])
        structured = row.get("format", "json_object" if task in STRUCTURED_TASKS else "text") == "json_object"
        request = prompt("Prepare an introductory exercise.", structured=structured, options=GenerationOptions(
            max_tokens=256, stop_sequences=row.get("stop_sequences"),
        ))
        for arm in ("fixed", "task_based"):
            started = perf_counter_ns()
            try:
                selected = select_model(task, request, REGISTRY, provider="gemini" if arm == "fixed" else None).provider
            except RoutingError:
                selected = None
            yield {"experiment": "task_routing", "case": row["id"], "arm": arm, "latency_ms": elapsed(started),
                   "expected": row["expected"], "selected": selected, "correct": selected == row["expected"]}


def evaluation_trials(data):
    quiz = json.dumps(mcqs(data))
    grounded = data["retrieval"][0]
    text = {
        "mcqs": quiz, "fenced": "```json\n" + quiz + "\n```",
        "malformed": '{"questions": [', "array": "[]", "bad_index": json.dumps(mcqs(data, correct_option=4)),
        "duplicate": json.dumps(mcqs(data, question_text="Repeated stem?")),
        "refusal": '{"refusal":"Synthetic refusal"}', "education": data["education"][0]["answer"],
        "empty": " ", "citation": grounded["answer"] + " [1]", "bad_citation": grounded["answer"] + " [99]",
        "uncited": grounded["answer"], "abstention": "The supplied context does not explain the voltage.",
    }
    for row in data["responses"]:
        task = TaskType(row["task"])
        structured = task in STRUCTURED_TASKS
        question = (grounded["question"] if task == TaskType.RAG_RESPONSE else data["education"][0]["question"])
        request = prompt(question, structured=structured)
        response = GenerationResponse(text=text[row["fixture"]], model=MODELS["gemini"],
                                      finish_reason=row.get("finish", "stop"))
        for arm in ("disabled", "enabled"):
            started = perf_counter_ns()
            evaluation = None
            if arm == "enabled":
                evaluation, _ = evaluate_response(
                    task, request, response, context=EvaluationContext(question=question, source_ids=frozenset({1})),
                    parse=QUESTION_PARSER if structured else None,
                )
            yield {
                "experiment": "evaluator", "case": row["id"], "arm": arm, "latency_ms": elapsed(started),
                "label_valid": row["valid"], "structured": structured,
                "accepted": evaluation.accepted if evaluation else True,
                "failures": evaluation.failures if evaluation else (),
            }


def fallback_trials(data):
    task = TaskType.ASSESSMENT_GENERATION
    request = prompt("Generate five easy mathematics MCQs in a JSON object.", structured=True)
    answer = json.dumps(mcqs(data))
    policy = ConvergencePolicy(max_attempts=3, deadline_seconds=4)

    for row in data["failures"]:
        for arm in ("disabled", "enabled"):
            wire = WireFixture("groq", '{"questions": [' if row["primary"] == "invalid_json" else answer,
                               status=200 if row["primary"] == "invalid_json" else row["primary"])
            backup = WireFixture("gemini", answer)
            attempted = []
            corrections = []

            def route(task, request, *, provider=None):
                decision = select_model(task, request, REGISTRY, provider=provider,
                                        provider_order={task: ("groq", "gemini")})
                return replace(decision, alternatives=()) if arm == "disabled" else decision

            with httpx.Client(transport=httpx.MockTransport(wire.groq), trust_env=False) as client:
                adapters = {
                    "groq": GroqProvider(model=MODELS["groq"], api_key=SecretStr("synthetic-offline"), client=client),
                    "gemini": GeminiProvider(SimpleNamespace(models=SimpleNamespace(generate_content=backup.gemini))),
                }

                def execute(provider, model, req, timeout):
                    attempted.append(provider)
                    corrections.append(len(req.messages) > len(request.messages))
                    if provider == "gemini" and row["alternate"] != 200:
                        raise ProviderError("Synthetic alternate failure", status_code=row["alternate"])
                    return GenerationHandler(model=model, provider=adapters[provider]).generate(req, timeout=timeout)

                started = perf_counter_ns()
                try:
                    result = converge(task, request, route=route, execute=execute, parse=QUESTION_PARSER, policy=policy)
                    completed = result.parsed is not None
                    error = None
                except ConvergenceError as exc:
                    completed, error = False, type(exc).__name__
                duration = elapsed(started)
            yield {
                "experiment": "fallback", "case": row["id"], "arm": arm, "latency_ms": duration,
                "primary_failed": row["primary"] != 200,
                "recoverable": row["primary"] != 200 and row["fallback_expected"],
                "completed": completed, "expected_enabled_completion": row["fallback_expected"],
                "recovered": completed and "gemini" in attempted, "attempts": attempted,
                "correction_flags": corrections, "error": error,
            }


def performance_trials(data):
    task = TaskType.TUTOR_EXPLANATION
    request = prompt(data["education"][0]["question"])
    for row in data["performance"]:
        history = {}
        outcomes = dict(zip(MODELS, row["holdout"], strict=True))
        delays = dict(zip(MODELS, row["latencies_ms"], strict=True))
        for provider, training in zip(MODELS, (row["primary_training"], row["alternate_training"]), strict=True):
            history[(provider, MODELS[provider])] = ModelPerformance(
                ranking_samples=len(training), attempt_success_rate=mean(training),
                latency_samples=len(training), average_latency_ms=delays[provider],
            )

        def lookup(_task, keys):
            return {key: history[key] for key in keys}

        for arm in ("fixed", "performance_aware"):
            started = perf_counter_ns()
            decision = select_model(task, request, REGISTRY, performance_lookup=lookup if arm == "performance_aware" else None)
            yield {
                "experiment": "performance_routing", "case": row["id"], "arm": arm, "latency_ms": elapsed(started),
                "selected": decision.provider, "expected": row["expected"], "correct": decision.provider == row["expected"],
                "holdout_success": outcomes[decision.provider] == 200,
                "simulated_latency_ms": delays[decision.provider], "training_samples": [h.ranking_samples for h in history.values()],
            }


def roadmap_trials(data):
    topics = data["course_objectives"][0]["topics"]
    for row in data["roadmaps"]:
        raw = json.dumps(roadmap(topics, row["variant"]))
        started = perf_counter_ns()
        try:
            validate_roadmap(raw)
            valid = True
        except ValueError:
            valid = False
        yield {
            "experiment": "roadmap_validation", "case": row["id"], "arm": "validator", "latency_ms": elapsed(started),
            "label_valid": row["valid"], "accepted": valid, "correct": valid == row["valid"],
        }

    for objective in data["course_objectives"]:
        preferences = {k: v for k, v in objective.items() if k != "topics"}
        preferences["title"] = objective["subject"]
        context = {"weak_subtopics": [objective["topics"][0]]}
        options = ConvergencePolicy(max_attempts=3, deadline_seconds=4)
        sent = []

        def execute(_provider, model, request, _timeout):
            sent.append(request.messages[-1].content)
            variant = "cycle" if len(sent) == 1 else "fork"
            return GenerationResponse(
                text=json.dumps(roadmap(objective["topics"], variant)), model=model, finish_reason="stop",
            )

        with (patch("app.services.llm_service.route_generation", new=partial(select_model, registry=REGISTRY)),
              patch("app.services.llm_service._execute_generation", new=execute)):
            started = perf_counter_ns()
            graph = generate_roadmap(preferences, context, budget=GenerationBudget.start(options))
            duration = elapsed(started)
        yield {
            "experiment": "roadmap_generation", "case": objective["subject"], "arm": "corrective_generation",
            "latency_ms": duration, "structurally_valid": bool(graph.entry_topic_ids), "attempts": len(sent),
            "context_forwarded": all(
                json.dumps({"course": preferences, "student_context": context}, ensure_ascii=False) in message
                for message in sent
            ), "topics": [node.title for node in graph.nodes if node.kind == "topic"],
        }
