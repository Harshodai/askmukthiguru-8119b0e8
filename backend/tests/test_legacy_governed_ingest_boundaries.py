"""Legacy ingestion paths fail closed when governed evidence intake is active."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api import admin as admin_api
from app.api import ingest as ingest_api
from app.config import settings
from tasks import ingest_tasks


@pytest.mark.parametrize(
    "flag",
    [
        "canonical_evidence_document_intake_enabled",
        "canonical_evidence_timed_caption_intake_enabled",
    ],
)
def test_book_task_refuses_before_progress_or_import(monkeypatch, flag):
    monkeypatch.setattr(settings, flag, True)
    update = MagicMock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", update)

    with pytest.raises(RuntimeError, match="Legacy book ingestion is disabled"):
        ingest_tasks.ingest_book_task.run("book.json", "collection", job_id="job")

    update.assert_not_called()


def test_book_task_positional_job_id_is_marked_failed_on_task_failure(monkeypatch):
    update = MagicMock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", update)

    ingest_tasks.ingest_book_task.on_failure(
        RuntimeError(
            "Legacy book ingestion is disabled while canonical evidence intake is enabled"
        ),
        "task-1",
        ("book.json", "collection", "job-1"),
        {},
        None,
    )

    update.assert_called_once_with(
        "job-1",
        "failed",
        error_message=(
            "[permanent] Legacy book ingestion is disabled while canonical evidence intake is enabled"
        ),
    )


def test_book_task_keeps_legacy_path_when_governed_flags_are_off(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    called = []

    async def fake_ingest(path, collection):
        called.append((path, collection))
        return {"status": "success", "chunks_indexed": 1}

    monkeypatch.setattr(ingest_tasks.AsyncTask, "run_async", lambda _self, coro: asyncio.run(coro))
    import ingest.book_ingest as book_ingest

    monkeypatch.setattr(book_ingest, "ingest_book", fake_ingest)
    result = ingest_tasks.ingest_book_task.run("book.json", "collection")

    assert result["status"] == "success"
    assert called == [("book.json", "collection")]


@pytest.mark.parametrize(
    "flag",
    [
        "canonical_evidence_document_intake_enabled",
        "canonical_evidence_timed_caption_intake_enabled",
    ],
)
def test_book_admin_route_refuses_before_enqueue(monkeypatch, flag):
    monkeypatch.setattr(settings, flag, True)
    from tasks.ingest_tasks import ingest_book_task

    enqueue = MagicMock()
    monkeypatch.setattr(ingest_book_task, "apply_async", enqueue)

    with pytest.raises(HTTPException) as caught:
        asyncio.run(admin_api.ingest_book_endpoint(admin={"is_superuser": True}))

    assert caught.value.status_code == 503
    assert "canonical evidence intake is enabled" in caught.value.detail
    enqueue.assert_not_called()


def test_book_admin_route_keeps_legacy_enqueue_when_governed_flags_are_off(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    from tasks.ingest_tasks import ingest_book_task

    task_result = MagicMock(id="task-1")
    enqueue = MagicMock(return_value=task_result)
    monkeypatch.setattr(ingest_book_task, "apply_async", enqueue)

    response = asyncio.run(admin_api.ingest_book_endpoint(admin={"is_superuser": True}))

    enqueue.assert_called_once_with(
        args=["data/book/The_Four_Sacred_Secrets_structure.json", "spiritual_wisdom_contextual"]
    )
    assert response["status"] == "queued"


def _request() -> Request:
    return Request(
        {"type": "http", "method": "POST", "path": "/api/ingest/federated", "headers": []}
    )


@pytest.mark.parametrize(
    "flag",
    [
        "canonical_evidence_document_intake_enabled",
        "canonical_evidence_timed_caption_intake_enabled",
    ],
)
def test_federated_route_refuses_before_validation_or_engine(monkeypatch, flag):
    monkeypatch.setattr(settings, "federated_ingest_enabled", True)
    monkeypatch.setattr(settings, flag, True)
    validate = MagicMock(side_effect=AssertionError("validation must not run"))
    monkeypatch.setattr(ingest_api, "_validate_federated_source", validate)
    body = ingest_api.FederatedIngestRequest(source_type="pdf_doctrine", source_ref="/tmp/book.pdf")

    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            ingest_api.ingest_federated_endpoint.__wrapped__(
                _request(), body, {"is_superuser": True}, MagicMock(), None
            )
        )

    assert caught.value.status_code == 503
    assert "canonical evidence intake is enabled" in caught.value.detail
    validate.assert_not_called()


def test_federated_route_keeps_legacy_path_when_governed_flags_are_off(monkeypatch):
    monkeypatch.setattr(settings, "federated_ingest_enabled", True)
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(ingest_api, "_validate_federated_source", lambda *_: "/tmp/book.pdf")
    engine = MagicMock()
    engine.ingest_source.return_value = {"status": "success", "chunks_ingested": 2}
    from ingest import federated_engine

    monkeypatch.setattr(federated_engine, "FederatedDataSourceIngestionEngine", lambda **_: engine)
    monkeypatch.setattr(
        ingest_api.asyncio, "to_thread", lambda fn, **kwargs: asyncio.sleep(0, result=fn(**kwargs))
    )
    body = ingest_api.FederatedIngestRequest(source_type="pdf_doctrine", source_ref="/tmp/book.pdf")
    response = asyncio.run(
        ingest_api.ingest_federated_endpoint.__wrapped__(
            _request(), body, {"is_superuser": True}, MagicMock(), None
        )
    )

    assert response.status == "success"
    engine.ingest_source.assert_called_once()


@pytest.mark.parametrize(
    "flag",
    [
        "canonical_evidence_document_intake_enabled",
        "canonical_evidence_timed_caption_intake_enabled",
    ],
)
def test_federated_engine_refuses_direct_call_before_adapter_fetch(monkeypatch, flag):
    monkeypatch.setattr(settings, flag, True)
    from ingest.federated_engine import FederatedDataSourceIngestionEngine

    instance = FederatedDataSourceIngestionEngine()
    adapter = MagicMock()
    instance.adapters["pdf_doctrine"] = adapter

    with pytest.raises(RuntimeError, match="Federated ingestion is disabled"):
        instance.ingest_source("pdf_doctrine", "/tmp/book.pdf")

    adapter.fetch.assert_not_called()


def test_federated_engine_keeps_legacy_path_when_governed_flags_are_off(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    from ingest.federated_engine import FederatedDataSourceIngestionEngine

    instance = FederatedDataSourceIngestionEngine(
        qdrant_service=MagicMock(upsert_chunks=MagicMock(return_value=1)),
        embedder=MagicMock(encode=MagicMock(return_value=[[0.1, 0.2]])),
    )
    adapter = MagicMock()
    adapter.fetch.return_value = [{"content": "teaching"}]
    adapter.parse_and_chunk.return_value = [
        {"content": "teaching", "metadata": {"domain_rights_status": "licensed"}}
    ]
    instance.adapters["pdf_doctrine"] = adapter

    result = instance.ingest_source("pdf_doctrine", "/tmp/book.pdf")

    assert result["status"] == "success"
    adapter.fetch.assert_called_once()
