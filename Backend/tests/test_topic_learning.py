import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session
from types import SimpleNamespace

from app.core.config import settings
from app.models import StudyDocument
from app.orchestration.tasks import TaskType
from app.rosetta.handler import ProviderError
from app.rosetta.schemas import GenerationResponse
from app.services import llm_service
from generation_fixtures import lesson_fixture
from test_app_integration import gemini_response
from test_courses import api, auth, create
from test_database_integration import database

ASSESSMENTS = "/api/v1/assessments"
DAILY = "/api/v1/daily-quizzes"
TUTOR = "/api/v1/tutor"


@pytest.fixture
def learning(api, monkeypatch):
    client, calls, _, events = api
    default_execute = llm_service._execute_generation
    lesson_outcomes = []
    def execute(provider, model, request, timeout):
        prompt = request.messages[-1].content
        if "Write an educational lesson" in prompt:
            outcome = lesson_outcomes.pop(0) if lesson_outcomes else lesson_fixture()
            if callable(outcome):
                outcome = outcome()
            calls.append((provider, request))
            if isinstance(outcome, Exception):
                raise outcome
            text = json.dumps(outcome)
        elif "Create exactly" in prompt:
            calls.append((provider, request))
            text = gemini_response(prompt).text
        elif request.response_format == "text":
            calls.append((provider, request))
            text = "A Python variable stores a value."
        else:
            return default_execute(provider, model, request, timeout)
        return GenerationResponse(text=text, model=model, finish_reason="stop")
    monkeypatch.setattr(llm_service, "_execute_generation", execute)
    course = create(client)
    assert course.status_code == 201, course.text
    return client, f"/api/v1/courses/{course.json()['id']}", calls, events, lesson_outcomes


def post(client, path, payload=None, key="request", owner="owner"):
    return client.post(path, headers={**auth(owner), "Idempotency-Key": key}, json=payload)


def assessment(client, path, key, count=10):
    response = post(client, path, {"difficulty": "medium", "question_count": count, "confirmed": True}, key)
    assert response.status_code == 201, response.text
    assert "correct_option" not in response.json()["questions"][0]
    return response.json()


def grade(client, assessment_data, correct):
    response = post(client, f"{ASSESSMENTS}/{assessment_data['id']}/submit", {
        "answers": [{"question_id": item["id"], "selected_option": 0 if i < correct else 1}
                    for i, item in enumerate(assessment_data["questions"])],
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_lesson_requests_are_explicit_corrected_and_reused(learning):
    client, course, calls, events, outcomes = learning
    path = course + "/topics/values"
    assert client.get(path + "/learning", headers=auth()).json()["lesson"] is None
    assert len(calls) == 1
    outcomes.extend([ProviderError("temporary", status_code=503), {"summary": "incomplete"}])
    lesson = post(client, path + "/lesson")
    assert lesson.status_code == 200, lesson.text
    assert lesson.json()["explanation"] == lesson_fixture()["explanation"]
    assert [provider for provider, _ in calls][1:] == ["gemini", "groq", "groq"]
    assert any("Beginner" in message.content and "Values and types" in message.content for message in calls[-1][1].messages)
    assert events[-1].task == TaskType.TOPIC_LESSON
    assert events[-1].fallback
    assert post(client, path + "/lesson").json() == lesson.json()
    assert client.get(path + "/learning", headers=auth()).json()["lesson"] == lesson.json()
    assert client.get(path + "/learning", headers=auth("other")).status_code == 404
    assert post(client, path + "/lesson", owner="other").status_code == 404
    assert post(client, course + "/topics/group/lesson").status_code == 404
    assert post(client, course + "/archive").status_code == 200
    assert post(client, path + "/lesson").json() == lesson.json()
    assert post(client, course + "/topics/files/lesson").status_code == 409
    assert len(calls) == 4


def test_failed_lesson_and_concurrent_requests_keep_one_saved_record(learning):
    client, course, calls, _, outcomes = learning
    path = course + "/topics/values"
    outcomes.extend([{}] * 3)
    assert post(client, path + "/lesson").status_code == 502
    assert client.get(path + "/learning", headers=auth()).json()["lesson"] is None
    started, release = Event(), Event()

    def blocked():
        started.set()
        assert release.wait(10)
        return lesson_fixture()

    outcomes.append(blocked)
    with ThreadPoolExecutor() as executor:
        pending = executor.submit(post, client, path + "/lesson")
        try:
            assert started.wait(10)
            assert post(client, path + "/lesson").status_code == 409
        finally:
            release.set()
        saved = pending.result(timeout=10)
    assert saved.status_code == 200, saved.text
    assert post(client, path + "/lesson").json() == saved.json()
    assert len(calls) == 5


def test_assessment_mastery_uses_latest_eligible_result_and_preserves_manual_progress(learning, monkeypatch):
    client, course, calls, _, _ = learning
    path = course + "/topics/values"
    assert post(client, path + "/assessments", {"difficulty": "medium", "question_count": 10}).status_code == 422
    assert post(client, path + "/assessments", {"difficulty": "medium", "question_count": 10, "confirmed": False}).status_code == 422
    assert len(calls) == 1
    small = assessment(client, path + "/assessments", "small", 5)
    grade(client, small, 5)
    unrelated = post(client, ASSESSMENTS + "/generate", {"topic": "Values and types", "difficulty": "medium", "question_count": 10})
    assert unrelated.status_code == 201
    grade(client, unrelated.json(), 10)
    other = assessment(client, course + "/topics/loops/assessments", "other")
    grade(client, other, 10)
    overview = client.get(path + "/learning", headers=auth()).json()
    assert overview["mastery"]["status"] == "insufficient_evidence"
    assert [item["id"] for item in overview["assessments"]] == [small["id"]]

    latest = assessment(client, path + "/assessments", "latest")
    qualifying = assessment(client, path + "/assessments", "qualifying")
    assert "Values and types" in calls[-1][1].messages[-1].content
    calls_before_replay = len(calls)
    replay = assessment(client, path + "/assessments", "qualifying")
    assert replay["id"] == qualifying["id"]
    assert len(calls) == calls_before_replay
    assert post(client, path + "/assessments", {
        "difficulty": "hard", "question_count": 10, "confirmed": True,
    }, "qualifying").status_code == 409
    grade(client, qualifying, 8)
    data = client.get(path + "/learning", headers=auth()).json()
    assert data["mastery"]["status"] == "mastered"
    assert data["mastery"]["evidence"]["accuracy"] == 80
    assert data["topic"]["status"] == "not_started"

    monkeypatch.setattr(settings, "TOPIC_MASTERY_THRESHOLD", 90)
    assert client.get(path + "/learning", headers=auth()).json()["mastery"]["status"] == "developing"
    monkeypatch.setattr(settings, "TOPIC_MASTERY_THRESHOLD", 80)
    grade(client, latest, 7)
    grade(client, assessment(client, path + "/assessments", "newer-short", 5), 5)
    mastery = client.get(path + "/learning", headers=auth()).json()["mastery"]
    assert mastery["status"] == "developing" and mastery["evidence"]["id"] == latest["id"]

    another_course = create(client, "another").json()["id"]
    assert client.get(f"/api/v1/courses/{another_course}/topics/values/learning", headers=auth()).json()["assessments"] == []
    assert client.get(f"{ASSESSMENTS}/{latest['id']}", headers=auth("other")).status_code == 404
    assert post(client, path + "/assessments", {
        "difficulty": "medium", "question_count": 10, "confirmed": True,
    }, owner="other").status_code == 404
    assert client.put(path + "/progress", headers=auth(), json={"status": "completed"}).status_code == 200
    summary = client.get("/api/v1/dashboard/learning", headers=auth()).json()
    assert summary["active_course_count"] == 2 and summary["completed_topics"] == 1
    assert next(row for row in summary["courses"] if row["title"] and row["completed_required_topics"])["percentage"] == 33.33
    assert any(row["kind"] == "assessment_submitted" for row in summary["recent_activity"])
    assert client.get(path + "/learning", headers=auth()).json()["mastery"]["status"] == "developing"
    assert client.get("/api/v1/dashboard/learning", headers=auth("other")).json()["recent_activity"] == []


def test_topic_tutor_keeps_general_and_document_modes(learning, database, monkeypatch):
    client, course, calls, _, _ = learning
    path = course + "/topics/values/tutor"
    first = post(client, path, {}).json()
    assert first["document_ids"] == []
    assert post(client, path, {}).json()["id"] == first["id"]
    result = post(client, TUTOR + "/chat", {"conversation_id": first["id"], "question": "How do variables work?"})
    assert result.status_code == 200, result.text
    assert "Values and types" in calls[-1][1].messages[-1].content
    assert client.get(TUTOR + f"/conversations/{first['id']}/messages", headers=auth("other")).status_code == 404

    document = str(uuid4())
    with Session(database) as db:
        db.add(StudyDocument(id=document, student_id="owner", filename="notes.txt", file_type="txt", file_size=10,
                             file_path="fixture", status="ready", chunk_count=1))
        db.commit()
    grounded = post(client, path, {"document_ids": [document]}).json()
    assert grounded["id"] != first["id"] and grounded["document_ids"] == [document]
    monkeypatch.setattr("app.api.tutor.get_multiple_document_retriever", lambda *_: SimpleNamespace())
    def grounded_answer(**params):
        assert params["student_context"].course_topic.topic_title == "Values and types"
        assert params["student_context"].document_ids == {document}
        return {"answer": "Grounded explanation.", "sources": []}
    monkeypatch.setattr("app.api.tutor.answer_question", grounded_answer)
    assert post(client, TUTOR + "/chat", {"conversation_id": grounded["id"], "question": "Summarize the notes"}).status_code == 200
    assert post(client, path, {}, owner="other").status_code == 404
    assert post(client, path, {"document_ids": [str(uuid4())]}).status_code == 404
    assert client.delete(TUTOR + f"/conversations/{first['id']}", headers=auth()).status_code == 200
    assert post(client, path, {}).json()["id"] != first["id"]


def test_topic_daily_practice_uses_owned_context_and_active_challenge_rule(learning):
    client, course, calls, _, _ = learning
    challenge_prefs = {"duration_days": 7, "questions_per_day": 3, "difficulty": "medium"}
    path = course + "/topics/values/daily-practice"
    general = post(client, DAILY + "/challenges", {**challenge_prefs, "topic": "Algebra"})
    assert general.status_code == 201
    blocked = post(client, path, challenge_prefs)
    assert blocked.status_code == 409 and "active challenge" in blocked.json()["detail"]
    assert post(client, DAILY + f"/challenges/{general.json()['id']}/cancel").status_code == 200
    created = post(client, path, challenge_prefs)
    assert created.status_code == 201, created.text
    challenge_id = created.json()["id"]
    assert post(client, path, challenge_prefs).json()["id"] == challenge_id
    assert post(client, path, {**challenge_prefs, "difficulty": "easy"}).status_code == 409
    assert post(client, course + "/topics/loops/daily-practice", challenge_prefs).status_code == 409
    today = client.get(DAILY + "/today", headers=auth())
    assert today.status_code == 200, today.text
    assert today.json()["challenge_id"] == challenge_id
    assert "Values and types" in calls[-1][1].messages[-1].content
    assert client.get(DAILY + f"/challenges/{challenge_id}", headers=auth("other")).status_code == 404
    assert post(client, path, challenge_prefs, owner="other").status_code == 404
