"""Celery tasks for web content ingestion."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from celery import shared_task

from app.config import settings
from ingestion.web_ingest_pipeline import SourceTooLargeError, UnsafeSourceTargetError
from tasks.worker_loop import run_in_worker_loop

logger = logging.getLogger(__name__)


def _sanitize_url(url: str) -> str:
    """Remove query string and fragment from URL for safe logging."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<invalid-url>"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _record_web_ingestion_run(
    *,
    run_id: str,
    source: str,
    chunks_added: int,
    duration_ms: int,
    status: str,
    error_log: str | None = None,
) -> None:
    try:
        from app.telemetry_db import log_ingestion_run

        run_in_worker_loop(
            log_ingestion_run(
                {
                    "id": run_id,
                    "source": source,
                    "chunks_added": chunks_added,
                    "embedding_model": getattr(settings, "embedding_model", None),
                    "duration_ms": duration_ms,
                    "status": status,
                    "error_log": error_log,
                }
            )
        )
    except (RuntimeError, OSError, ValueError, TypeError) as telemetry_err:
        logger.debug("log_ingestion_run failed (non-fatal): %s", telemetry_err)


@shared_task(
    bind=True,
    max_retries=getattr(settings, "ingest_url_max_retries", 2),
    default_retry_delay=getattr(settings, "ingest_url_retry_delay", 30),
    soft_time_limit=getattr(settings, "ingest_url_soft_time_limit", 120),
    time_limit=getattr(settings, "ingest_url_time_limit", 180),
)
def ingest_url_task(self, url: str, mode: str = "auto", tenant_id: str | None = None) -> dict:
    """Fetch a URL, extract clean text, chunk it, index into doctrine, return chunk metadata."""
    import time as _time
    import uuid as _uuid

    safe_url = _sanitize_url(url)
    run_id = str(_uuid.uuid4())
    start_ts = _time.time()
    governed = settings.canonical_evidence_document_intake_enabled
    has_tenant = isinstance(tenant_id, str) and bool(tenant_id.strip())
    if governed != has_tenant:
        raise ValueError(
            "Canonical web intake flag and queued tenant do not match; refusing legacy fallback"
        )

    try:
        if governed:
            from ingestion.web_ingest_pipeline import fetch_document

            document = run_in_worker_loop(fetch_document(url, mode=mode))
            result = _index_document(document, tenant_id=tenant_id.strip())
            if (
                not isinstance(result, dict)
                or result.get("status") != "success"
                or result.get("publication_state") != "pending_review"
            ):
                raise RuntimeError("Canonical web intake did not create a pending review release")
            logger.info(
                "ingest_url_task: registered %d review span(s) for %s",
                result.get("spans_registered", 0),
                safe_url,
            )
            _record_web_ingestion_run(
                run_id=run_id,
                source=safe_url,
                chunks_added=0,
                duration_ms=int((_time.time() - start_ts) * 1000),
                status="pending_review",
            )
            return {
                "url": url,
                "chunks": 0,
                "status": "ok",
                "publication_state": "pending_review",
                "release_id": result.get("release_id"),
                "spans_registered": result.get("spans_registered", 0),
            }

        from ingestion.web_ingest_pipeline import ingest_url

        chunks = run_in_worker_loop(ingest_url(url, mode=mode))
        logger.info("ingest_url_task: %s → %d chunks", safe_url, len(chunks))
        if chunks:
            _index_chunks(chunks)
            logger.info(
                "ingest_url_task: %d chunks indexed into doctrine for %s", len(chunks), safe_url
            )
        status = "ok" if chunks else "partial"
        _record_web_ingestion_run(
            run_id=run_id,
            source=safe_url,
            chunks_added=len(chunks),
            duration_ms=int((_time.time() - start_ts) * 1000),
            status=status,
            error_log=None if chunks else "No chunks extracted from URL",
        )
        return {"url": url, "chunks": len(chunks), "status": status}
    except Exception as exc:
        logger.warning("ingest_url_task failed for %s: %s", safe_url, type(exc).__name__)
        _record_web_ingestion_run(
            run_id=run_id,
            source=safe_url,
            chunks_added=0,
            duration_ms=int((_time.time() - start_ts) * 1000),
            status="failed",
            error_log=str(exc)[:500],
        )
        if isinstance(exc, (SourceTooLargeError, UnsafeSourceTargetError)):
            raise
        raise self.retry(exc=exc)


def _index_chunks(chunks: list[dict]) -> None:
    """Embed and upsert chunks into Qdrant via the pipeline's ingest_raw_text."""

    pipeline = _build_ingestion_pipeline()
    for chunk in chunks:
        text = chunk.get("text", "")
        if not text.strip():
            continue
        run_in_worker_loop(
            pipeline.ingest_raw_text(
                text=text,
                source_url=chunk.get("source", ""),
                title=chunk.get("title", ""),
                content_type="web_ingestion",
            )
        )


def _build_ingestion_pipeline():
    from ingest.pipeline import IngestionPipeline
    from services.embedding_service import get_embedding_service
    from services.qdrant_service import QdrantService

    return IngestionPipeline(
        qdrant_service=QdrantService(),
        embedding_service=get_embedding_service(),
        ollama_service=None,
        lightrag_service=None,
        ocr_service=None,
        semantic_cache_service=None,
    )


def _index_document(document, *, tenant_id: str) -> dict:
    """Register one exact extracted web document for review; never publish it."""
    pipeline = _build_ingestion_pipeline()
    result = run_in_worker_loop(
        pipeline.ingest_raw_text(
            text=document.text,
            source_url=document.url,
            title=document.title,
            content_type="document",
            tenant_id=tenant_id,
        )
    )
    return result if isinstance(result, dict) else {}
