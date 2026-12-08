"""M3 review: a failed RestoreMirrorSweeper start must show as degraded in /api/health.

Why: the sweeper is best-effort (boot must not crash), but a log-only warning let
a dead sweeper go unnoticed while receipt mirrors piled up.
"""

from unittest.mock import MagicMock

from fastapi.testclient import TestClient

import app.dependencies as _app_deps
from app.config import settings
from app.main import app


async def _true(*_a, **_k):
    return True


def _container() -> MagicMock:
    c = MagicMock()
    c.qdrant.health_check.return_value = True
    c.ollama.health_check = _true
    c.ollama.is_circuit_open = lambda: False
    c.embedding.encode_single_full.return_value = {"dense": [0.0] * settings.embedding_dimension}
    c.guardrails.is_available = True
    c.guardrails.provider_name = "mock"
    c.exact_cache.is_available = True
    c.semantic_cache.is_available = True
    c.lightrag_degraded = False
    c.graph_warmup_status = "ready"
    c.job_queue.queue_size = 0
    c.ocr.health_check.return_value = True
    c.embedding._encoder = MagicMock()
    for g in ("fast_graph", "standard_graph", "deep_graph"):
        setattr(c, g, MagicMock())
    c.exact_cache = MagicMock()
    c.exact_cache.is_available = True
    c.semantic_cache = MagicMock()
    c.semantic_cache.is_available = True
    return c


def _health(monkeypatch, sweeper_error):
    import app.api.health as health_mod

    monkeypatch.setattr(_app_deps, "startup_complete", True)
    monkeypatch.setattr(_app_deps, "restore_mirror_sweeper_error", sweeper_error)
    monkeypatch.setattr(health_mod, "_check_redis", lambda c: _true())
    monkeypatch.setattr(health_mod, "_check_neo4j", lambda c: _true())
    monkeypatch.setattr(
        health_mod,
        "inspect_runtime_artifacts",
        lambda: {"readiness_ok": True, "missing_required": [], "present": 1, "total": 1},
    )
    monkeypatch.setattr(health_mod.settings, "metrics_scrape_token", "tok", raising=False)
    container = _container()

    async def _get():
        return container

    app.dependency_overrides[_app_deps.get_container] = _get
    try:
        r = TestClient(app).get("/api/health", headers={"Authorization": "Bearer tok"})
    finally:
        app.dependency_overrides.clear()
    return r.json()


def test_sweeper_start_failure_reported_degraded(monkeypatch):
    data = _health(monkeypatch, "RuntimeError")
    assert data["services"]["restore_mirror_sweeper"]["ok"] is False
    assert data["status"] == "degraded"


def test_sweeper_ok_reported_healthy(monkeypatch):
    data = _health(monkeypatch, None)
    assert data["services"]["restore_mirror_sweeper"]["ok"] is True
