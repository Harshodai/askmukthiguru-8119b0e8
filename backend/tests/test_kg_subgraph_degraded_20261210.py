"""``/api/kg/personal-subgraph`` must distinguish a failed graph from an empty graph.

The route used to return ``nodes=[]`` for a timeout, a raised exception, an unwired
memory service and a genuinely empty personal graph alike, so the client rendered an
infrastructure failure as "you have no concepts yet". These tests pin the contract:
only the *real* empty answer and the anonymous case are non-degraded, and each failure
mode names itself in ``degraded_reason``.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.kg import router
from services.auth_service import get_current_user_from_supabase


def _authed_user():
    return {"id": "user-123", "email": "seeker@example.com", "is_superuser": False}


def _anon_user():
    return {"id": "anonymous", "is_anonymous": True}


def _make_app():
    """Minimal FastAPI app exposing only the kg router (no app.main import)."""
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return app


def _client_with(user_factory) -> TestClient:
    app = _make_app()
    app.dependency_overrides[get_current_user_from_supabase] = user_factory
    return TestClient(app)


def _get_with_service(mock_svc, path: str = "/api/kg/personal-subgraph"):
    """Call the route with an explicit (possibly None) memory service on the container."""
    client = _client_with(_authed_user)
    with patch("app.api.kg.get_container") as mock_get:
        container = MagicMock()
        container.memory_service = mock_svc
        mock_get.return_value = container
        return client.get(path)


# ── Degraded: the graph backend did not answer ────────────────────────────────


@pytest.mark.parametrize(
    ("service", "expected_reason"),
    [
        (None, "unavailable"),
        (
            MagicMock(build_personal_knowledge_graph=AsyncMock(side_effect=TimeoutError())),
            "timeout",
        ),
        (
            MagicMock(
                build_personal_knowledge_graph=AsyncMock(side_effect=RuntimeError("db down"))
            ),
            "upstream_error",
        ),
        (
            MagicMock(build_personal_knowledge_graph=AsyncMock(return_value=["not", "a", "dict"])),
            "malformed",
        ),
    ],
    ids=["unwired-service", "timeout", "exception", "malformed-result"],
)
def test_failure_modes_are_degraded(service, expected_reason):
    """Every backend failure is reported as degraded, with a machine-readable reason."""
    resp = _get_with_service(service)

    assert resp.status_code == 200  # unchanged: the message lives in the payload
    body = resp.json()
    assert body["degraded"] is True
    assert body["degraded_reason"] == expected_reason
    assert body["nodes"] == []
    assert body["edges"] == []
    assert body["count"] == 0


# ── Not degraded: a real, trustworthy answer ──────────────────────────────────


def test_generated_empty_graph_is_not_degraded():
    """An empty personal graph is a real answer, not an outage."""
    mock_svc = MagicMock()
    mock_svc.build_personal_knowledge_graph = AsyncMock(return_value={"nodes": [], "edges": []})

    resp = _get_with_service(mock_svc)

    assert resp.status_code == 200
    body = resp.json()
    assert body["degraded"] is False
    assert body["degraded_reason"] is None
    assert body["nodes"] == []
    assert body["count"] == 0


def test_populated_graph_is_not_degraded():
    """A served graph keeps the field present-but-false so clients can branch on it."""
    fake_result = {
        "nodes": [{"id": "memory:m1", "label": "Stillness", "type": "Memory"}],
        "edges": [],
    }
    mock_svc = MagicMock()
    mock_svc.build_personal_knowledge_graph = AsyncMock(return_value=fake_result)

    resp = _get_with_service(mock_svc)

    body = resp.json()
    assert body["degraded"] is False
    assert body["count"] == 1


def test_anonymous_empty_graph_is_not_degraded():
    """Anonymous callers genuinely have no personal graph — that is not a failure."""
    client = _client_with(_anon_user)

    with patch("app.api.kg.get_container") as mock_get:
        mock_get.return_value = MagicMock()
        resp = client.get("/api/kg/personal-subgraph")
        # Anonymous short-circuits before the container is even needed.
        mock_get.assert_not_called()

    assert resp.status_code == 200
    body = resp.json()
    assert body["degraded"] is False
    assert body["degraded_reason"] is None
    assert body["nodes"] == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
