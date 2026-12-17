import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import main
from app.core.database import get_db
from app.core.security import create_access_token
from app.course_models import CourseTopic, LearningCourse, TopicPrerequisite
from app.models import Student
from app.orchestration.model_registry import GEMINI_DEFAULT_MODEL, build_model_registry
from app.orchestration.router import select_model
from app.orchestration.tasks import TaskType
from app.rosetta.handler import ProviderError
from app.rosetta.schemas import GenerationResponse
from app.services import llm_service
from app.services.roadmap_generation import validate_roadmap
from test_database_integration import database

BASE = "/api/v1/courses"
PREFERENCES = {
    "title": "Python for reporting",
    "subject": "Python",
    "current_knowledge_level": "Beginner",
    "target_knowledge_level": "Intermediate",
    "learning_objective": "Automate weekly data reports",
    "duration_days": 28,
    "daily_study_minutes": 30,
}


def curriculum():
    nodes = [
        ("stage", "Python fundamentals", "stage", None, [], True),
        ("group", "Core programming", "group", "stage", [], True),
        ("values", "Values and types", "topic", "group", [], True),
        ("loops", "Iteration", "topic", "group", ["values"], True),
        ("files", "File parsing", "topic", "stage", ["values"], True),
        ("charts", "Chart formatting", "topic", "stage", ["files"], False),
    ]
    return {
        "entry_topic_ids": ["values"],
        "nodes": [
            {
                "id": identifier, "title": title, "kind": kind, "parent_id": parent,
                "prerequisite_ids": prerequisites, "required": required, "order": order,
                "description": f"Practice {title.lower()} in short reporting tasks.",
                "learning_objectives": [f"Apply {title.lower()} to a reporting task"],
            }
            for order, (identifier, title, kind, parent, prerequisites, required) in enumerate(nodes, 1)
        ],
    }


@pytest.fixture
def api(database, monkeypatch):
    def sessions():
        with Session(database, autoflush=False) as session:
            yield session

    registry = build_model_registry(
        gemini_model=GEMINI_DEFAULT_MODEL, gemini_configured=True,
        groq_model="openai/gpt-oss-20b", groq_configured=True,
    )

    def route(task, request, **kwargs):
        return select_model(task, request, registry, **kwargs)

    def execute(provider, model, request, timeout):
        calls.append((provider, request))
        value = outcomes.pop(0) if outcomes else curriculum()
        if isinstance(value, Exception):
            raise value
        if callable(value):
            value = value()
        return GenerationResponse(text=json.dumps(value), model=model, finish_reason="stop")

    calls, outcomes, events = [], [], []
    monkeypatch.setitem(main.app.dependency_overrides, get_db, sessions)
    monkeypatch.setattr(llm_service, "route_generation", route)
    monkeypatch.setattr(llm_service, "_execute_generation", execute)
    monkeypatch.setattr(llm_service.settings, "LLM_MAX_GENERATION_ATTEMPTS", 3)
    monkeypatch.setattr(llm_service.settings, "LLM_EXECUTION_MONITORING_ENABLED", True)
    monkeypatch.setattr(llm_service, "publish_executions", events.extend)
    with TestClient(main.app) as client:
        with Session(database) as db:
            db.add_all([
                Student(id="owner", name="Fixture Learner", email="owner@example.edu",
                        interests=["Python reporting"], learning_goals="Automate Python reporting."),
                Student(id="other", name="Second Student", email="other@example.edu"),
            ])
            db.commit()
        yield client, calls, outcomes, events


def auth(student="owner"):
    return {"Authorization": f"Bearer {create_access_token(student)}"}


def create(client, key="course-1", payload=None, student="owner"):
    return client.post(BASE, headers={**auth(student), "Idempotency-Key": key}, json=payload or PREFERENCES)


def test_multiple_owned_courses_graph_and_preferences(api):
    client, calls, _, events = api
    assert client.get(BASE).status_code == 401
    assert client.post(BASE, headers=auth(), json=PREFERENCES).status_code == 422
    assert client.get(BASE, headers=auth()).json() == []
    first = create(client, payload={**PREFERENCES, "learning_objective": "Reports for owner@example.edu"})
    second = create(client, "course-2", {**PREFERENCES, "title": "Python for analytics"})
    assert first.status_code == second.status_code == 201, (first.text, second.text)
    first_id, second_id = first.json()["id"], second.json()["id"]
    assert first_id != second_id
    assert [course["id"] for course in client.get(BASE, headers=auth()).json()] == [second_id, first_id]
    assert client.get(BASE, headers=auth(), params={"limit": 1, "offset": 1}).json()[0]["id"] == first_id

    prompt = calls[0][1].messages[-1].content
    assert "owner@example.edu" not in prompt
    assert all(value in prompt for value in ["Beginner", "Intermediate", "Python reporting", "daily_study_minutes"])
    assert all(event.task == TaskType.ROADMAP_GENERATION for event in events)

    path = f"{BASE}/{first_id}"
    graph = client.get(f"{path}/roadmap", headers=auth()).json()
    assert graph["entry_topic_ids"] == ["values"]
    assert {edge["kind"] for edge in graph["edges"]} == {"prerequisite", "hierarchy"}
    assert graph["nodes"][2]["status"] == "not_started"
    patch = client.patch(path, headers=auth(), json={"daily_study_minutes": None, "title": "Reporting"})
    assert patch.status_code == 200
    assert patch.json()["daily_study_minutes"] is None
    assert patch.json()["title"] == "Reporting"
    assert client.patch(path, headers=auth(), json={"title": None}).status_code == 422
    assert client.get(f"{path}/roadmap", headers=auth()).json() == graph


@pytest.mark.parametrize(("change", "message"), [
    ("missing", "learning_objectives"),
    ("duplicate", "Duplicate node identifiers"),
    ("redundant", "Redundant node titles"),
    ("bad_reference", "Invalid prerequisite references"),
    ("cycle", "Circular prerequisites"),
    ("parent", "Invalid parent relationship"),
    ("unreachable", "Unreachable learning topics"),
    ("oversize", "at most 48"),
    ("optional_dependency", "Required topics cannot depend on optional topics"),
])
def test_rejects_invalid_graphs(change, message):
    graph = curriculum()
    nodes = graph["nodes"]
    if change == "missing":
        del nodes[-1]["learning_objectives"]
    elif change == "duplicate":
        nodes[-1]["id"] = nodes[-2]["id"]
    elif change == "redundant":
        nodes[-1]["title"] = nodes[-2]["title"].upper() + "!"
    elif change == "bad_reference":
        nodes[-1]["prerequisite_ids"] = ["absent"]
    elif change == "cycle":
        nodes[2]["prerequisite_ids"] = ["loops"]
    elif change == "parent":
        nodes[3]["parent_id"] = "values"
    elif change == "unreachable":
        nodes[3]["prerequisite_ids"] = []
    elif change == "oversize":
        nodes *= 9
    elif change == "optional_dependency":
        nodes[3]["prerequisite_ids"] = ["charts"]
    with pytest.raises(ValueError, match=message):
        validate_roadmap(json.dumps(graph))


def test_progress_persistence_archive_and_isolation(api):
    client, _, _, _ = api
    course = create(client).json()
    second = create(client, "course-2").json()
    path, second_path = (f"{BASE}/{item['id']}" for item in (course, second))
    values = f"{path}/topics/values"
    assert client.put(f"{values}/progress", headers=auth(), json={"status": "in_progress"}).json()[
        "progress_updated_at"
    ]
    complete = client.put(f"{values}/progress", headers=auth(), json={"status": "completed"}).json()
    assert client.put(f"{values}/progress", headers=auth(), json={"status": "completed"}).json() == complete
    assert client.get(values, headers=auth()).json() == complete
    assert client.get(f"{second_path}/topics/values", headers=auth()).json()["status"] == "not_started"
    assert client.get(f"{path}/topics/group", headers=auth()).json()["status"] == "in_progress"
    assert client.put(f"{path}/topics/group/progress", headers=auth(), json={"status": "completed"}).status_code == 409
    client.put(f"{path}/topics/charts/progress", headers=auth(), json={"status": "completed"}).raise_for_status()
    assert client.get(f"{path}/progress", headers=auth()).json() == {
        "course_id": course["id"], "required_topics": 3, "completed_required_topics": 1, "percentage": 33.33,
    }
    assert client.get(f"{second_path}/progress", headers=auth()).json()["percentage"] == 0

    for method, suffix, body in (
        ("GET", "", None), ("GET", "/roadmap", None), ("GET", "/topics/values", None),
        ("GET", "/progress", None), ("PATCH", "", {"title": "Foreign edit"}),
        ("PUT", "/topics/values/progress", {"status": "not_started"}),
        ("POST", "/archive", None), ("POST", "/resume", None),
    ):
        assert client.request(method, path + suffix, headers=auth("other"), json=body).status_code == 404
    assert client.get(BASE, headers=auth("other")).json() == []
    assert create(client, student="other").status_code == 201

    archived = client.post(f"{path}/archive", headers=auth()).json()
    assert archived["status"] == "archived"
    assert client.post(f"{path}/archive", headers=auth()).json() == archived
    assert client.put(f"{values}/progress", headers=auth(), json={"status": "not_started"}).status_code == 409
    assert client.get(values, headers=auth()).json() == complete
    assert client.post(f"{path}/resume", headers=auth()).json()["status"] == "active"
    for topic in ("loops", "files"):
        client.put(f"{path}/topics/{topic}/progress", headers=auth(), json={"status": "completed"}).raise_for_status()
    assert client.get(f"{path}/progress", headers=auth()).json()["percentage"] == 100


def test_invalid_generation_releases_lease_and_never_persists_partial_graph(api, database):
    client, calls, outcomes, events = api
    outcomes.extend([{"nodes": []}] * 3)
    assert create(client).status_code == 502
    assert client.get(BASE, headers=auth()).json() == []
    with Session(database) as db:
        reserved_id = db.scalar(select(LearningCourse.id))
        assert db.scalar(select(func.count()).select_from(CourseTopic)) == 0
        assert db.scalar(select(func.count()).select_from(TopicPrerequisite)) == 0
    assert [provider for provider, _ in calls] == ["gemini", "gemini", "groq"]
    assert any("Regenerate the whole graph" in message.content for message in calls[1][1].messages)
    retried = create(client)
    assert retried.status_code == 201 and retried.json()["id"] == reserved_id
    assert events[-1].task == TaskType.ROADMAP_GENERATION


def test_provider_failure_falls_back_and_replay_skips_inference(api):
    client, calls, outcomes, _ = api
    outcomes.append(ProviderError("Synthetic outage", status_code=503))
    first = create(client)
    assert first.status_code == 201, first.text
    assert [provider for provider, _ in calls] == ["gemini", "groq"]
    replay = create(client)
    assert replay.status_code == 201 and replay.json() == first.json()
    assert create(client, payload={**PREFERENCES, "title": "Different request"}).status_code == 409
    assert len(calls) == 2


def test_concurrent_duplicate_submissions_dispatch_once(api):
    client, calls, outcomes, _ = api
    started, release = Event(), Event()

    def slow_provider():
        started.set()
        assert release.wait(10)
        return curriculum()

    outcomes.append(slow_provider)
    with ThreadPoolExecutor() as executor:
        pending = executor.submit(create, client)
        try:
            assert started.wait(10)
            assert create(client).status_code == 409
            assert client.get(BASE, headers=auth()).json() == []
        finally:
            release.set()
        first = pending.result(timeout=10)
    assert first.status_code == 201, first.text
    assert create(client).json() == first.json()
    assert len(calls) == 1
