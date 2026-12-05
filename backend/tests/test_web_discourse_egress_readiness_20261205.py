"""Web search must distinguish temporary egress refusal from empty results."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import search_routes
from app.dependencies import get_container_async
from services.auth_service import get_optional_user


def _client(service):
    app = FastAPI()
    app.state.limiter = search_routes.limiter
    app.include_router(search_routes.router)
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(web_search=service)
    app.dependency_overrides[get_optional_user] = lambda: {"id": "test"}
    return TestClient(app)


def test_unavailable_before_calling_provider():
    service = SimpleNamespace(search=AsyncMock())
    response = _client(service).post("/api/search/web-discourse", json={"query": "peace"})
    assert response.status_code == 503
    assert response.json()["detail"] == "Web search is temporarily unavailable"
    service.search.assert_not_awaited()


def test_allowed_search_still_returns_bounded_results(monkeypatch):
    monkeypatch.setattr("ingestion.web_ingest_pipeline._require_isolated_egress", lambda: None)
    monkeypatch.setattr(search_routes, "resolve_anon_identity", lambda user, session: user)
    service = SimpleNamespace(search=AsyncMock(return_value=[{"title": "One"}, {"title": "Two"}]))
    response = _client(service).post(
        "/api/search/web-discourse", json={"query": "peace", "max_results": 1}
    )
    assert response.status_code == 200
    assert response.json()["results"] == [{"title": "One"}]
    assert response.json()["count"] == 1
    service.search.assert_awaited_once()
