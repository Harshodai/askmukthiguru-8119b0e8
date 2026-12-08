from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

URL = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"


@pytest.mark.parametrize("governed", [True, False])
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/admin/ingest-url", {"url": URL, "mode": "auto"}),
        ("/api/admin/admin/ingest-url", {"url": URL, "mode": "auto"}),
        ("/api/admin/reingest", {"source": URL, "mode": "url"}),
    ],
)
def test_http_web_enqueue_routes_fail_closed_without_dispatch(monkeypatch, governed, path, body):
    from app.api import admin
    from tasks import web_ingest_tasks

    monkeypatch.setattr(admin.settings, "canonical_evidence_document_intake_enabled", governed)
    task = SimpleNamespace(delay=Mock())
    monkeypatch.setattr(web_ingest_tasks, "ingest_url_task", task)
    app = FastAPI()
    app.include_router(admin.admin_router, prefix="/api/admin")
    app.dependency_overrides[admin._require_admin] = lambda: {
        "is_superuser": True,
        "tenant_id": "tenant",
    }
    app.dependency_overrides[admin.get_container_async] = lambda: SimpleNamespace(redis_client=None)

    with TestClient(app) as client:
        response = client.post(path, json=body)

    assert response.status_code == 503
    task.delay.assert_not_called()
