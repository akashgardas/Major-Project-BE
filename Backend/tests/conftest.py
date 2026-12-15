import pytest

from app.core.config import settings


@pytest.fixture(autouse=True)
def isolate_execution_monitoring(monkeypatch):
    """Tests opt into telemetry only with a disposable store or a captured sink."""
    monkeypatch.setattr(settings, "LLM_EXECUTION_MONITORING_ENABLED", False)
    monkeypatch.setattr(settings, "LLM_PERFORMANCE_ROUTING_ENABLED", False)
