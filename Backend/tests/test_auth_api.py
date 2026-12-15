from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.main import app
from app.core.database import Base, get_db
from app.core.config import settings
from app.models import PasswordResetToken

@pytest.fixture(scope="session", autouse=True)
def test_engine(tmp_path_factory):
    path = (tmp_path_factory.mktemp("auth") / "auth.db").as_posix()
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)

    def test_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = test_session
    try:
        yield engine
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()

@pytest.fixture
def client():
    return TestClient(app)

def test_health_check(client):
    res = client.get("/api/v1/health")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "healthy"
    assert data["service"] == "personalized-learning-platform"

def test_weak_password_registration(client):
    res = client.post("/api/v1/auth/register", json={
        "name": "Alex Student",
        "email": "alex@example.edu",
        "password": "weakpassword"
    })
    assert res.status_code == 422
    assert "error" in res.json()
    assert "weakpassword" not in res.text
    assert all("input" not in entry for entry in res.json()["error"]["details"])

def test_valid_registration_and_duplicate(client):
    payload = {
        "name": "Alex Student",
        "email": "alex@example.edu",
        "password": "SecurePassword123!"
    }
    # First registration
    res = client.post("/api/v1/auth/register", json=payload)
    assert res.status_code == 201
    data = res.json()
    assert "access_token" in data
    assert data["student"]["email"] == "alex@example.edu"
    assert "refresh_token" in res.cookies

    # Duplicate registration
    dup_res = client.post("/api/v1/auth/register", json=payload)
    assert dup_res.status_code == 409
    assert "Email is already registered" in dup_res.json()["detail"]

def test_login_invalid_and_valid(client):
    # Invalid password
    bad_res = client.post("/api/v1/auth/login", json={
        "email": "alex@example.edu",
        "password": "WrongPassword999!"
    })
    assert bad_res.status_code == 401

    # Valid password
    good_res = client.post("/api/v1/auth/login", json={
        "email": "alex@example.edu",
        "password": "SecurePassword123!"
    })
    assert good_res.status_code == 200
    data = good_res.json()
    assert "access_token" in data
    assert data["student"]["name"] == "Alex Student"
    assert "refresh_token" in good_res.cookies

def test_authenticated_me_route(client):
    # Login to get token
    login_res = client.post("/api/v1/auth/login", json={
        "email": "alex@example.edu",
        "password": "SecurePassword123!"
    })
    token = login_res.json()["access_token"]

    # Valid access token
    me_res = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_res.status_code == 200
    assert me_res.json()["email"] == "alex@example.edu"

    # Missing token
    unauth_res = client.get("/api/v1/auth/me")
    assert unauth_res.status_code == 401

    # Invalid token
    bad_token_res = client.get("/api/v1/auth/me", headers={"Authorization": "Bearer invalid.token.value"})
    assert bad_token_res.status_code == 401

def test_refresh_token_flow(client):
    login_res = client.post("/api/v1/auth/login", json={
        "email": "alex@example.edu",
        "password": "SecurePassword123!"
    })
    cookie = login_res.cookies.get("refresh_token")
    client.cookies.set("refresh_token", cookie)

    ref_res = client.post("/api/v1/auth/refresh")
    assert ref_res.status_code == 200
    assert "access_token" in ref_res.json()

def test_forgot_and_reset_password(client, test_engine, caplog):
    for email in ("alex@example.edu", "unregistered@example.edu"):
        response = client.post("/api/v1/auth/forgot-password", json={"email": email})
        assert response.status_code == 503
        assert response.json()["detail"] == "Password reset email delivery is unavailable."
        assert email not in caplog.text
    with Session(test_engine) as db:
        assert db.query(PasswordResetToken).count() == 0

    # Invalid token
    bad_reset = client.post("/api/v1/auth/reset-password", json={
        "token": "invalid-token",
        "new_password": "BrandNewPassword999!"
    })
    assert bad_reset.status_code == 400


@pytest.fixture
def google_flow(client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-google-id")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-google-secret")
    monkeypatch.setattr(settings, "GOOGLE_REDIRECT_URI", "http://testserver/api/v1/auth/oauth/google/callback")
    monkeypatch.setattr(settings, "FRONTEND_URL", "http://localhost:5173")
    start = client.get("/api/v1/auth/oauth/google", follow_redirects=False)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert start.cookies["google_oauth_state"] == state
    assert "HttpOnly" in start.headers["set-cookie"]
    return {
        "path": "/api/v1/auth/oauth/google/callback", "params": {"state": state, "code": "sample-code"},
    }


def test_google_rejects_mismatched_state_before_contacting_google(client, monkeypatch, google_flow):
    upstream = Mock(side_effect=AssertionError("Unexpected Google request"))
    monkeypatch.setattr("app.api.auth.httpx.AsyncClient", upstream)
    response = client.get(google_flow["path"], params={"state": "mismatch", "code": "sample"}, follow_redirects=False)
    assert response.headers["location"].endswith("?oauth_error=invalid_state")
    assert "google_oauth_state=" in response.headers["set-cookie"]
    upstream.assert_not_called()


def test_google_success_restores_from_refresh_cookie_without_a_url_token(client, monkeypatch, google_flow):
    def respond(request):
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "mock-provider-token"})
        assert request.headers["Authorization"] == "Bearer mock-provider-token"
        return httpx.Response(200, json={
            "sub": "google-fixture", "email": "google-fixture@example.edu", "email_verified": True,
        })

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("app.api.auth.httpx.AsyncClient", lambda: upstream)
    response = client.get(
        google_flow["path"], params=google_flow["params"], follow_redirects=False,
    )
    assert response.headers["location"] == "http://localhost:5173/dashboard?auth=google"
    assert "refresh_token" in response.cookies
    restored = client.post("/api/v1/auth/refresh")
    profile = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {restored.json()['access_token']}"})
    assert profile.json()["email"] == "google-fixture@example.edu"


def test_google_provider_error_logs_status_without_response_body(client, monkeypatch, google_flow, caplog):
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(400, json={"error": "sensitive-provider-error"}),
    ))
    monkeypatch.setattr("app.api.auth.httpx.AsyncClient", lambda: upstream)
    response = client.get(google_flow["path"], params=google_flow["params"], follow_redirects=False)
    assert response.headers["location"].endswith("?oauth_error=token_exchange_failed")
    assert "status 400" in caplog.text
    assert "sensitive-provider-error" not in caplog.text

def test_logout(client):
    login_res = client.post("/api/v1/auth/login", json={
        "email": "alex@example.edu",
        "password": "SecurePassword123!"
    })
    token = login_res.json()["access_token"]
    cookie = login_res.cookies.get("refresh_token")
    client.cookies.set("refresh_token", cookie)

    logout_res = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert logout_res.status_code == 200
    assert logout_res.json()["message"] == "Logout successful"
