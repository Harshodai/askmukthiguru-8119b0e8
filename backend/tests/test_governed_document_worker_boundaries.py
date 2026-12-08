"""Worker and direct writer cannot downgrade document governance."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.config import settings
from ingest.pipeline import IngestionPipeline, SafeIngestionAbort
from tasks import ingest_tasks


@pytest.mark.parametrize(
    ("worker_governed", "required", "collection", "tenant"),
    [
        (False, True, None, "tenant"),
        (True, False, None, "tenant"),
        (True, True, "serving_collection", "tenant"),
        (True, True, "", "tenant"),
        (True, True, None, None),
    ],
)
def test_worker_rejects_mismatched_or_unsafe_jobs_before_progress(
    monkeypatch, worker_governed, required, collection, tenant
):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", worker_governed)
    progress = MagicMock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", progress)
    with pytest.raises(RuntimeError):
        ingest_tasks.ingest_document_task.run(
            "text",
            "https://example.test",
            "Title",
            job_id="job",
            tenant_id=tenant,
            qdrant_collection=collection,
            require_governed=required,
        )
    progress.assert_not_called()


@pytest.mark.parametrize("collection", ["", "scratch", "serving_collection"])
def test_direct_pipeline_rejects_collection_before_constructing_writer(monkeypatch, collection):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    writer = MagicMock(side_effect=AssertionError("writer constructed"))
    monkeypatch.setattr("ingest.pipeline.QdrantService", writer)
    pipeline = IngestionPipeline.__new__(IngestionPipeline)
    with pytest.raises(SafeIngestionAbort, match="overrides"):
        asyncio.run(
            pipeline.ingest_raw_text(
                "text",
                "https://example.test",
                "Title",
                content_type="document",
                qdrant_collection=collection,
                tenant_id="tenant",
            )
        )
    writer.assert_not_called()


@pytest.mark.parametrize("collection", ["spiritual_wisdom_contextual", "arbitrary_collection"])
def test_production_direct_pipeline_rejects_collection_before_writer(monkeypatch, collection):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "is_production", True)
    writer = MagicMock(side_effect=AssertionError("writer constructed"))
    monkeypatch.setattr("ingest.pipeline.QdrantService", writer)
    pipeline = IngestionPipeline.__new__(IngestionPipeline)
    with pytest.raises(SafeIngestionAbort, match="overrides"):
        asyncio.run(
            pipeline.ingest_raw_text(
                "text", "https://example.test", "Title", qdrant_collection=collection
            )
        )
    writer.assert_not_called()


def test_direct_pipeline_rejects_unsupported_raw_content_type(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    pipeline = IngestionPipeline.__new__(IngestionPipeline)
    with pytest.raises(SafeIngestionAbort, match="content type"):
        asyncio.run(pipeline.ingest_raw_text("text", "https://example.test", "Title"))


def test_governed_worker_dispatches_to_pipeline_with_tenant(monkeypatch):
    from app import dependencies

    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    seen = {}

    async def ingest(**kwargs):
        seen.update(kwargs)
        return {"status": "success", "publication_state": "pending_review", "chunks_indexed": 0}

    monkeypatch.setattr(
        dependencies,
        "get_container",
        lambda: SimpleNamespace(ingestion=SimpleNamespace(ingest_raw_text=ingest)),
    )
    monkeypatch.setattr(ingest_tasks.AsyncTask, "run_async", lambda self, coro: asyncio.run(coro))
    monkeypatch.setattr("app.telemetry_db.log_ingestion_run", lambda *args: _noop())

    result = ingest_tasks.ingest_document_task.run(
        "text", "https://example.test", "Title", tenant_id="tenant", require_governed=True
    )
    assert result["result"]["publication_state"] == "pending_review"
    assert seen["tenant_id"] == "tenant"
    assert seen["qdrant_collection"] is None


def test_queued_legacy_document_failure_marks_correct_job_terminal(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    progress = MagicMock()
    monkeypatch.setattr(ingest_tasks, "update_job_progress", progress)
    result = ingest_tasks.ingest_document_task.apply(
        args=["text", "https://example.test", "Title", ["tag"], False, "job-123"],
        throw=False,
    )
    assert result.state == "FAILURE"
    assert isinstance(result.result, RuntimeError)
    progress.assert_called_once()
    assert progress.call_args.args == ("job-123", "failed")
    assert progress.call_args.kwargs["error_message"].startswith("[permanent]")


async def _noop():
    return None
