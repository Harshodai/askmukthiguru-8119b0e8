import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from ingestion import web_ingest_pipeline as web

URL = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetch", ["fetch_static", "_fetch_static", "fetch_dynamic", "fetch_stealth"]
)
async def test_all_web_fetch_entry_points_fail_closed_without_network(monkeypatch, fetch):
    client = Mock()
    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(web.WebFetchEgressUnavailable):
        await getattr(web, fetch)(URL)
    client.assert_not_called()


@pytest.mark.parametrize("governed", [True, False])
def test_queued_web_task_fails_without_fetch_or_retry(monkeypatch, governed):
    from tasks import web_ingest_tasks

    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", governed
    )
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", asyncio.run)
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", Mock())
    register, retry, client = Mock(), Mock(), Mock()
    monkeypatch.setattr(web_ingest_tasks, "_index_document", register)
    monkeypatch.setattr(web_ingest_tasks.ingest_url_task, "retry", retry)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    kwargs = {"tenant_id": "tenant"} if governed else {}

    result = web_ingest_tasks.ingest_url_task.apply(args=(URL,), kwargs=kwargs, throw=False)

    assert result.state == "FAILURE"
    assert isinstance(result.result, web.WebFetchEgressUnavailable)
    client.assert_not_called()
    retry.assert_not_called()
    register.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("governed", [True, False])
@pytest.mark.parametrize("route", ["ingest", "reingest"])
async def test_admin_web_routes_refuse_before_enqueue(monkeypatch, governed, route):
    from app.api import admin
    from tasks import web_ingest_tasks

    monkeypatch.setattr(admin.settings, "canonical_evidence_document_intake_enabled", governed)
    delay = Mock()
    monkeypatch.setattr(web_ingest_tasks, "ingest_url_task", SimpleNamespace(delay=delay))
    user = {"is_superuser": True, "tenant_id": "tenant"}

    with pytest.raises(HTTPException) as raised:
        if route == "ingest":
            await admin.admin_ingest_url(url=URL, mode="auto", user=user)
        else:
            await admin.admin_reingest(
                body=admin.ReingestRequest(source=URL, mode="url"),
                user=user,
                container=SimpleNamespace(redis_client=None),
            )

    assert raised.value.status_code == 503
    delay.assert_not_called()
