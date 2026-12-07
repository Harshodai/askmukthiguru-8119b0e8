"""Document routes must not bypass canonical intake through client parameters."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api import ingest
from app.config import settings
from tasks.ingest_tasks import ingest_document_task


def _raw(body, user, container):
    return asyncio.run(
        ingest.ingest_raw_text_endpoint.__wrapped__(
            request=MagicMock(), body=body, user=user, container=container, _tenant=None
        )
    )


@pytest.mark.parametrize("override", ["", " ", "scratch_test", "governed_evidence_v1"])
def test_governed_override_rejected_before_job_or_enqueue(monkeypatch, override):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    enqueue = MagicMock()
    monkeypatch.setattr(ingest_document_task, "apply_async", enqueue)
    container = MagicMock()
    body = ingest.RawTextIngestRequest(
        text="text", source_url="https://example.test", qdrant_collection=override
    )
    with pytest.raises(HTTPException) as error:
        _raw(body, {"is_superuser": True, "tenant_id": "tenant"}, container)
    assert error.value.status_code == 400
    container.supabase_client.table.assert_not_called()
    enqueue.assert_not_called()


@pytest.mark.parametrize("tenant", [None, "", "  "])
def test_governed_raw_requires_explicit_tenant_before_job(monkeypatch, tenant):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    enqueue = MagicMock()
    monkeypatch.setattr(ingest_document_task, "apply_async", enqueue)
    container = MagicMock()
    body = ingest.RawTextIngestRequest(text="text", source_url="https://example.test")
    with pytest.raises(HTTPException) as error:
        _raw(body, {"is_superuser": True, "tenant_id": tenant}, container)
    assert error.value.status_code == 400
    container.supabase_client.table.assert_not_called()
    enqueue.assert_not_called()


@pytest.mark.parametrize("governed", [True, False])
def test_raw_dispatch_preserves_governance_and_legacy_override(monkeypatch, governed):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", governed)
    monkeypatch.setattr(settings, "is_production", False)
    enqueue = MagicMock()
    monkeypatch.setattr(ingest_document_task, "apply_async", enqueue)
    body = ingest.RawTextIngestRequest(
        text="text",
        source_url="https://example.test",
        qdrant_collection=None if governed else "scratch",
    )
    result = _raw(
        body,
        {"is_superuser": True, "app_metadata": {"tenant_id": " tenant "}},
        SimpleNamespace(supabase_client=None),
    )
    assert result.status == "processing"
    assert enqueue.call_args.kwargs["kwargs"] == (
        {"qdrant_collection": None, "tenant_id": "tenant", "require_governed": True}
        if governed
        else {"qdrant_collection": "scratch"}
    )


@pytest.mark.parametrize("override", ["spiritual_wisdom_contextual", "arbitrary_collection"])
def test_production_override_rejected_before_job_or_enqueue(monkeypatch, override):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "is_production", True)
    enqueue = MagicMock()
    monkeypatch.setattr(ingest_document_task, "apply_async", enqueue)
    container = MagicMock()
    body = ingest.RawTextIngestRequest(
        text="text", source_url="https://example.test", qdrant_collection=override
    )
    with pytest.raises(HTTPException) as error:
        _raw(body, {"is_superuser": True}, container)
    assert error.value.status_code == 400
    container.supabase_client.table.assert_not_called()
    enqueue.assert_not_called()


def test_governed_pdf_refused_before_read_or_enqueue(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    enqueue = MagicMock()
    monkeypatch.setattr(ingest_document_task, "apply_async", enqueue)
    file = SimpleNamespace(filename="test.pdf", read=AsyncMock())
    container = MagicMock()
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            ingest.ingest_upload_endpoint.__wrapped__(
                request=MagicMock(),
                file=file,
                max_accuracy=False,
                tags="general",
                user={"is_superuser": True},
                container=container,
                _tenant=None,
            )
        )
    assert error.value.status_code == 503
    file.read.assert_not_awaited()
    container.supabase_client.table.assert_not_called()
    enqueue.assert_not_called()


def test_legacy_pdf_upload_fails_closed(monkeypatch):
    """e4a3b0838: the legacy route no longer parses untrusted bytes in the API process."""
    import pypdf

    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_pdf_intake_enabled", False)
    enqueue = MagicMock()
    monkeypatch.setattr(ingest_document_task, "apply_async", enqueue)
    reader = MagicMock()
    monkeypatch.setattr(pypdf, "PdfReader", reader)
    file = SimpleNamespace(filename="test.pdf", read=AsyncMock(return_value=b"%PDF fixture"))
    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            ingest.ingest_upload_endpoint.__wrapped__(
                request=MagicMock(),
                file=file,
                max_accuracy=False,
                tags="general",
                user={"is_superuser": True},
                container=SimpleNamespace(supabase_client=None),
                _tenant=None,
            )
        )
    assert refused.value.status_code == 503
    reader.assert_not_called()
    file.read.assert_not_called()
    enqueue.assert_not_called()
