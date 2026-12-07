from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.asyncio
async def test_admin_web_routes_queue_verified_tenant_only_when_governed(monkeypatch):
    from app.api import admin
    from ingestion import web_ingest_pipeline
    from tasks import web_ingest_tasks

    monkeypatch.setattr(admin.settings, "canonical_evidence_document_intake_enabled", True)
    monkeypatch.setattr(web_ingest_pipeline, "_require_isolated_egress", lambda: None)
    # OPEN-ENG-37 dispatch gate: no ingest_untrusted worker in unit tests; stub the liveness check.
    monkeypatch.setattr("ingest.youtube_loader._require_untrusted_ingest_worker", lambda: None)
    monkeypatch.setattr(
        web_ingest_pipeline,
        "_validate_and_normalize",
        AsyncMock(side_effect=lambda url: url),
    )
    queued = Mock(return_value=SimpleNamespace(id="web-task-1"))
    monkeypatch.setattr(web_ingest_tasks, "ingest_url_task", SimpleNamespace(delay=queued))
    user = {"is_superuser": True, "tenant_id": "tenant-verified"}

    await admin.admin_ingest_url(url="https://example.org/teaching", mode="static", user=user)
    await admin.admin_reingest(
        body=admin.ReingestRequest(source="https://example.org/another", mode="url"),
        user=user,
        container=SimpleNamespace(redis_client=None),
    )

    assert queued.call_args_list == [
        (("https://example.org/teaching",), {"mode": "static", "tenant_id": "tenant-verified"}),
        (("https://example.org/another",), {"mode": "auto", "tenant_id": "tenant-verified"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["ingest", "reingest"])
async def test_governed_admin_web_routes_reject_missing_tenant(monkeypatch, route):
    from app.api import admin

    monkeypatch.setattr(admin.settings, "canonical_evidence_document_intake_enabled", True)
    with pytest.raises(HTTPException, match="authenticated tenant") as raised:
        if route == "ingest":
            await admin.admin_ingest_url(
                url="https://example.org/teaching", mode="auto", user={"is_superuser": True}
            )
        else:
            await admin.admin_reingest(
                body=admin.ReingestRequest(source="https://example.org/teaching", mode="url"),
                user={"is_superuser": True},
                container=SimpleNamespace(redis_client=None),
            )
    assert raised.value.status_code == 403


def test_worker_governed_path_uses_exact_page_text_and_returns_pending_release(monkeypatch):
    from ingestion import web_ingest_pipeline
    from tasks import web_ingest_tasks

    document = web_ingest_pipeline.IngestedDoc(
        url="https://example.org/teaching",
        title="Exact page title",
        text="Original extracted page text with punctuation,\nspacing, and full source fidelity.",
    )
    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", True
    )
    fetch = AsyncMock(return_value=document)
    monkeypatch.setattr(web_ingest_pipeline, "fetch_document", fetch)
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", _run)
    indexed = Mock(
        return_value={
            "status": "success",
            "publication_state": "pending_review",
            "release_id": "release-1",
            "spans_registered": 1,
        }
    )
    monkeypatch.setattr(web_ingest_tasks, "_index_document", indexed)
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", Mock())

    result = web_ingest_tasks.ingest_url_task.run(
        document.url, mode="static", tenant_id="tenant-verified"
    )

    fetch.assert_awaited_once_with(document.url, mode="static")
    indexed.assert_called_once_with(document, tenant_id="tenant-verified")
    assert result == {
        "url": document.url,
        "chunks": 0,
        "status": "ok",
        "publication_state": "pending_review",
        "release_id": "release-1",
        "spans_registered": 1,
    }


@pytest.mark.parametrize(
    ("flag_enabled", "tenant_id"),
    [(True, None), (False, "tenant-from-stale-queue")],
)
def test_worker_refuses_canonical_flag_and_queued_tenant_mismatch(
    monkeypatch, flag_enabled, tenant_id
):
    from ingestion import web_ingest_pipeline
    from tasks import web_ingest_tasks

    monkeypatch.setattr(
        web_ingest_tasks.settings,
        "canonical_evidence_document_intake_enabled",
        flag_enabled,
    )
    fetch = AsyncMock()
    monkeypatch.setattr(web_ingest_pipeline, "fetch_document", fetch)

    with pytest.raises(ValueError, match="flag and queued tenant do not match"):
        web_ingest_tasks.ingest_url_task.run("https://example.org/teaching", tenant_id=tenant_id)
    fetch.assert_not_awaited()


@pytest.mark.parametrize("has_chunks, expected_status", [(True, "ok"), (False, "partial")])
def test_worker_keeps_legacy_chunked_path_when_governed_intake_is_disabled(
    monkeypatch, has_chunks, expected_status
):
    from ingestion import web_ingest_pipeline
    from tasks import web_ingest_tasks

    chunks = [{"text": "legacy chunk", "source": "https://example.org/page"}] if has_chunks else []
    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", False
    )
    ingest_url = AsyncMock(return_value=chunks)
    monkeypatch.setattr(web_ingest_pipeline, "ingest_url", ingest_url)
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", _run)
    index_chunks = Mock()
    monkeypatch.setattr(web_ingest_tasks, "_index_chunks", index_chunks)
    record_run = Mock()
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", record_run)

    result = web_ingest_tasks.ingest_url_task.run("https://example.org/page", mode="static")

    ingest_url.assert_awaited_once_with("https://example.org/page", mode="static")
    if has_chunks:
        index_chunks.assert_called_once_with(chunks)
    else:
        index_chunks.assert_not_called()
    assert record_run.call_args.kwargs["status"] == expected_status
    assert result == {
        "url": "https://example.org/page",
        "chunks": len(chunks),
        "status": expected_status,
    }


def test_document_indexing_passes_exact_text_and_document_contract(monkeypatch):
    from ingestion.web_ingest_pipeline import IngestedDoc
    from tasks import web_ingest_tasks

    document = IngestedDoc(
        url="https://example.org/teaching",
        title="Exact page title",
        text="Original extracted page text; never reconstructed from chunks.",
    )
    pipeline = SimpleNamespace(
        ingest_raw_text=AsyncMock(
            return_value={"status": "success", "publication_state": "pending_review"}
        )
    )
    monkeypatch.setattr(web_ingest_tasks, "_build_ingestion_pipeline", lambda: pipeline)
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", _run)

    result = web_ingest_tasks._index_document(document, tenant_id="tenant-verified")

    assert result["publication_state"] == "pending_review"
    pipeline.ingest_raw_text.assert_awaited_once_with(
        text=document.text,
        source_url=document.url,
        title=document.title,
        content_type="document",
        tenant_id="tenant-verified",
    )


@pytest.mark.asyncio
async def test_fetch_document_returns_full_extracted_text_without_chunking(monkeypatch):
    from ingestion import web_ingest_pipeline

    document = web_ingest_pipeline.IngestedDoc(
        url="https://example.org/teaching",
        title="Page",
        text="Exact\nsource text. " + ("More extracted page text. " * 25),
    )
    monkeypatch.setattr(
        web_ingest_pipeline, "_validate_and_normalize", AsyncMock(return_value=document.url)
    )
    monkeypatch.setattr(web_ingest_pipeline, "fetch_static", AsyncMock(return_value=document))

    fetched = await web_ingest_pipeline.fetch_document(document.url, mode="static")

    assert fetched is document
