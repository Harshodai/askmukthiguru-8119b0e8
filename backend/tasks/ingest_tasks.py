"""Specialized Celery tasks for the ingestion pipeline.

Task types routed to separate queues:
  1. orchestrate_ingestion — full pipeline coordinator with job tracking
  2. ingest_playlist — playlist/channel ingestion via Celery chord
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Optional
from urllib.parse import urlsplit

from celery import Task
from httpx import HTTPError

from app.config import settings
from app.sanitization import sanitize_log_input
from celery_config import celery_app, update_job_progress
from tasks.worker_loop import run_in_worker_loop, worker_loop

logger = logging.getLogger(__name__)

# Only transient transport failures are automatically retried. Deterministic
# parse, quality, schema, authorization, and validation failures must surface to
# the job/DLQ instead of replaying partial writes indefinitely.
RETRYABLE_INGEST_ERRORS = (
    TimeoutError,
    ConnectionError,
    OSError,
    HTTPError,
)


def _youtube_ingestion_refusal(job_id: str | None) -> dict[str, Any] | None:
    from ingest.youtube_loader import _require_youtube_egress
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from services import egress_attestation

    try:
        # Why: this is where every untrusted ingest task starts. The attestation is TTL-cached
        # (60s), so a worker whose network changed after dispatch would still pass; drop the cache
        # so the task re-probes gateway health and the direct-egress canaries now (fail closed).
        egress_attestation.clear_cache()
        _require_youtube_egress()
    except WebFetchEgressUnavailable:
        if job_id:
            update_job_progress(job_id, "failed", error_message="Source fetching is unavailable")
        return {
            "status": "rejected",
            "classification": "source_egress_unavailable",
            "chunks_indexed": 0,
        }
    return None


def _source_url_refusal(
    url: str, job_id: str | None, *, youtube_only: bool = False
) -> dict[str, Any] | None:
    """Reject malformed or unsafe literal destinations before starting a task.

    DNS, redirects and connections are enforced independently by the gateway.
    This check must not resolve a hostname and then assume that answer is pinned.
    """
    from ingest.web_scraper import _validate_gateway_target_url

    try:
        if not isinstance(url, str) or url != url.strip():
            raise ValueError("Invalid source URL")
        _validate_gateway_target_url(url)
        parts = urlsplit(url)
        if youtube_only and (parts.hostname or "").lower() not in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtu.be",
        }:
            raise ValueError("Playlist source must be YouTube")
    except (ValueError, TypeError):
        if job_id:
            update_job_progress(job_id, "failed", error_message="Invalid source URL")
        return {"status": "rejected", "classification": "invalid_source_url", "chunks_indexed": 0}
    return None


def _invalidate_ingest_caches(container) -> None:
    """Drop serving caches after content reached the live collection (best effort)."""
    try:
        container.exact_cache.invalidate_all()
        container.semantic_cache.invalidate_all()
    except Exception as cache_e:
        logger.warning(f"Failed to invalidate cache: {cache_e}")


def classify_ingest_error(error: BaseException) -> str:
    """Classify a failed ingestion as 'no_speech' | 'permanent' | 'transient'.

    Mirrors scripts/ingestion/bulk_ingest_async.py's classify_error so both
    ingestion paths (host script and Celery task) bucket the same DLQ the
    same way. no_speech and permanent are not worth auto-retrying; only
    transient (network/rate-limit/timeout-shaped) errors are.
    """
    msg = str(error).lower()
    if "no speech detected" in msg:
        return "no_speech"
    permanent_signals = [
        "ingestion is disabled while canonical evidence intake is enabled",
        "document intake governance mismatch",
        "governed document intake requires a tenant",
        "extraction failed",
        "no transcript",
        "private video",
        "video unavailable",
        "has been removed",
        "does not exist",
        "sign in to confirm",
    ]
    for sig in permanent_signals:
        if sig in msg:
            return "permanent"
    return "transient"


class AsyncTask(Task):
    """Base task with async support on the per-process worker loop and failed-job tracking."""

    _loop: Optional[asyncio.AbstractEventLoop] = None

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        job_id = (kwargs.get("job_id") or kwargs.get("parent_job_id")) if kwargs else None
        if job_id is None and args:
            # Extract job_id from positional args using each task's documented signature.
            # Celery strips `self` for bound tasks, so indices are 0-based excluding self.
            #
            #   orchestrate_ingestion(video_url, language, metadata, job_id, tags, …) → args[3]
            #   ingest_playlist(playlist_url, language, tags, job_id)                → args[3]
            #   playlist_complete(results, playlist_url, parent_job_id, total_count) → args[2]
            #   ingest_document_task(text, source_url, title, tags, max_accuracy, job_id) → args[5]
            #
            # Use self.name to avoid ambiguity; fall back to None rather than
            # scanning and risking a serialised metadata/tags string being used.
            task_name = self.name or ""
            if "ingest_document_task" in task_name:
                candidate = args[5] if len(args) > 5 else None
            elif "ingest_book_task" in task_name:
                candidate = args[2] if len(args) > 2 else None
            elif "playlist_complete" in task_name:
                candidate = args[2] if len(args) > 2 else None
            else:
                # orchestrate_ingestion and ingest_playlist both put job_id at index 3
                candidate = args[3] if len(args) > 3 else None
            if isinstance(candidate, str) and candidate:
                job_id = candidate
        if job_id:
            category = classify_ingest_error(exc)
            update_job_progress(job_id, "failed", error_message=f"[{category}] {exc}")
        super().on_failure(exc, task_id, args, kwargs, einfo)

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        # T7-02 (CQ-011): one loop per worker process, shared by every task class.
        loop = worker_loop()
        asyncio.set_event_loop(loop)
        return loop

    def run_async(self, coro):
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop and running_loop.is_running():
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, coro).result()
        return run_in_worker_loop(coro)


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 1},
    retry_backoff=True,
    retry_jitter=True,
)
def ingest_book_task(
    self,
    json_path: str,
    collection: str,
    job_id: str = None,
) -> dict[str, Any]:
    """Ingest a PageIndex-JSON book into Qdrant + LightRAG + OKF (see ingest/book_ingest.py).

    Runs inside celery-worker so LightRAG can reach Neo4j over the internal
    Railway network -- the host-side scripts/ingestion/bulk_ingest_async.py
    path can only reach the public Qdrant proxy, not Neo4j's bolt port.
    """
    if (
        settings.canonical_evidence_document_intake_enabled
        or settings.canonical_evidence_timed_caption_intake_enabled
    ):
        # RuntimeError is deliberately outside RETRYABLE_INGEST_ERRORS: governed
        # mode cannot safely replay this legacy writer until it has a canonical
        # source/rights/timing contract.
        raise RuntimeError(
            "Legacy book ingestion is disabled while canonical evidence intake is enabled; "
            "use the governed canonical evidence workflow."
        )

    logger.info(f"Ingesting book: {json_path} -> {collection}")
    if job_id:
        update_job_progress(job_id, "running", progress_pct=10, worker_id=self.request.hostname)

    from ingest.book_ingest import ingest_book

    result = self.run_async(ingest_book(json_path, collection))

    # Why: ingest_book returns status "partial" when chunks were dropped or graph
    # pieces failed. ingest_jobs has no "partial" state, so (like the governed
    # playlist path) a partial run is marked "failed" with the report, never
    # "completed" -- partial ingestion must not look like success.
    if isinstance(result, dict) and result.get("status") == "partial":
        if job_id:
            update_job_progress(
                job_id,
                "failed",
                error_message=(
                    "Partial book ingestion: "
                    f"chunks_indexed={result.get('chunks_indexed')} "
                    f"chunks_dropped={result.get('chunks_dropped')} "
                    f"lightrag_chunks_failed={result.get('lightrag_chunks_failed')}"
                ),
            )
        logger.warning(f"Book ingestion partial: {result}")
        return result

    if job_id:
        update_job_progress(job_id, "completed", progress_pct=100)
    logger.info(f"Book ingestion done: {result}")
    return result


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 3},
    # Same value set on the task itself: the governed retries-exhausted check
    # reads self.max_retries, which retry_kwargs alone does not set.
    max_retries=3,
    retry_backoff=True,
    retry_jitter=True,
)
def orchestrate_ingestion(
    self,
    video_url: str,
    language: str = "en",
    metadata: Optional[dict[str, Any]] = None,
    job_id: str = None,
    tags: Optional[list[str]] = None,
    max_accuracy: bool = True,
    assistant_slug: Optional[str] = None,
    tenant_id: str | None = None,
    require_governed: bool = False,
) -> dict[str, Any]:
    """Orchestrate the full ingestion pipeline using the unified IngestionPipeline."""
    # Governed (scheduled) runs refuse to start on a worker with legacy settings or no tenant.
    _require_governed_caption_worker(require_governed, tenant_id)
    if require_governed:
        from ingest.pipeline import canonical_governed_video_id

        video_id = canonical_governed_video_id(video_url)
        if video_id is None:
            message = "Governed caption intake requires a single YouTube video"
            if job_id:
                update_job_progress(job_id, "failed", error_message=message)
            return {
                "status": "rejected",
                "reason": message,
                "classification": "invalid_source_video_identifier",
                "publication_state": None,
                "chunks_indexed": 0,
            }
        video_url = f"https://www.youtube.com/watch?v={video_id}"
    # Every route is untrusted, including direct task calls that bypass the API.
    refusal = _youtube_ingestion_refusal(job_id) or _source_url_refusal(video_url, job_id)
    if refusal is not None:
        return refusal
    logger.info(f"Orchestrating ingestion for: {video_url}")

    if job_id:
        update_job_progress(job_id, "running", progress_pct=10, worker_id=self.request.hostname)

    self.update_state(state="STARTED", meta={"progress_pct": 5, "stage": "fetching"})

    try:
        from app.dependencies import get_container

        container = get_container()

        # Define progress callback
        def progress_cb(msg: str, pct: float):
            if job_id:
                # Map 0.0-1.0 to 10-90% progress
                progress_pct = int(10 + pct * 80)
                update_job_progress(job_id, "running", progress_pct=progress_pct)

        # Run the unified pipeline
        # Run async function in Celery's event loop
        result = self.run_async(
            container.ingestion.ingest_url(
                video_url,
                max_accuracy=max_accuracy,
                on_progress=progress_cb,
                tags=tags or ["general"],
                assistant_slug=assistant_slug,
                **({"tenant_id": tenant_id} if tenant_id else {}),
            )
        )

        # A policy/quality rejection (e.g. empty or low-quality captions) is a
        # deterministic outcome, not an infrastructure fault. Raising here made
        # the Celery chord fail with ChordError, so playlist_complete never ran
        # and the parent job was stuck (§26.4.5). Return a structured, release-free
        # result instead so the aggregate can report a partial batch.
        if require_governed and isinstance(result, dict) and result.get("status") == "rejected":
            reason = result.get("message") or "Governed intake rejected"
            if job_id:
                update_job_progress(job_id, "failed", error_message=reason)
            return {
                "status": "rejected",
                "video_url": video_url,
                "reason": reason,
                "classification": "policy_rejection",
                "publication_state": None,
                "chunks_indexed": 0,
                "result": result,
            }

        # Anything else that is not a pending-review release (legacy result, error,
        # partial) is a failed member. Why return, not raise: RuntimeError is not in
        # RETRYABLE_INGEST_ERRORS, so raising never retried; it only failed the chord,
        # so playlist_complete never ran and a scheduled run (job_id=None) left no
        # report. A structured failure lets playlist_complete count it. An incomplete
        # release is still never treated as registered (status != "success").
        if require_governed and (
            not isinstance(result, dict)
            or result.get("status") != "success"
            or result.get("publication_state") != "pending_review"
        ):
            raw = result.get("status") if isinstance(result, dict) else None
            # Why: pipeline messages can embed str(e) from elsewhere; a fixed reason keeps
            # exception detail out of the job row and the returned (chord) result.
            reason = f"governed intake {raw or 'incomplete'}"
            if job_id:
                update_job_progress(job_id, "failed", error_message=reason)
            chunks = result.get("chunks_indexed", 0) if isinstance(result, dict) else 0
            if chunks:
                # Why: a partial result may already have indexed members into the live
                # collection, so serving caches must not keep stale answers.
                _invalidate_ingest_caches(container)
            return {
                "status": "partial" if raw == "partial" else "error",
                "video_url": video_url,
                "reason": reason,
                "classification": "incomplete_release",
                "publication_state": None,
                "chunks_indexed": chunks,
            }

        if isinstance(result, dict) and result.get("status") == "error":
            raise RuntimeError(result.get("message", "Ingestion failed"))

        if isinstance(result, dict) and result.get("status") in ("rejected", "partial"):
            if job_id:
                update_job_progress(
                    job_id,
                    "failed",
                    error_message=result.get("message") or f"Ingestion {result.get('status')}",
                )
            # Why: partial members were indexed into the live collection; skipping
            # invalidation left stale cached answers.
            if result.get("chunks_indexed", result.get("chunks_added", 0)):
                _invalidate_ingest_caches(container)
            return result

        chunks_indexed = 0
        if isinstance(result, dict):
            chunks_indexed = result.get("chunks_indexed", result.get("chunks_added", 0))

        if job_id:
            update_job_progress(
                job_id, "completed", progress_pct=100, chunks_indexed=chunks_indexed
            )

        # A review candidate has no serving impact until activation.
        if not isinstance(result, dict) or result.get("publication_state") != "pending_review":
            try:
                container.exact_cache.invalidate_all()
                container.semantic_cache.invalidate_all()
            except Exception as cache_e:
                logger.warning(f"Failed to invalidate cache: {cache_e}")

        final_source_url = video_url
        if isinstance(result, dict):
            final_source_url = str(result.get("final_url") or result.get("source_url") or video_url)

        out: dict[str, Any] = {
            "status": "success",
            "video_url": video_url,
            "source_url": final_source_url,
            "indexing": {"count": chunks_indexed},
            "result": result,
        }
        if isinstance(result, dict) and result.get("egress_provenance") is not None:
            out["egress_provenance"] = result["egress_provenance"]
        return out
    except Exception as exc:
        # Why: str(exc) may carry URLs/paths/credentials; log only the type at ERROR and
        # keep the full detail at DEBUG.
        logger.error(f"Orchestration failed for {video_url}: {type(exc).__name__}")
        logger.debug(f"Orchestration failure detail for {video_url}: {exc}")
        # Why: transient errors keep raising so autoretry (max 3) makes progress.
        # Deterministic faults (SafeIngestionAbort, registry outage) retry identically
        # and would fail the chord, so governed runs report them structurally; only the
        # exception TYPE is returned to avoid leaking details into results. Once retries
        # are exhausted a retryable error would also re-raise and fail the chord (no
        # playlist_complete, no scheduled-run report), so it is reported structurally too.
        retries_exhausted = self.request.retries >= self.max_retries
        if require_governed and (not isinstance(exc, RETRYABLE_INGEST_ERRORS) or retries_exhausted):
            if job_id:
                update_job_progress(job_id, "failed", error_message=type(exc).__name__)
            return {
                "status": "error",
                "video_url": video_url,
                "reason": type(exc).__name__,
                "classification": "ingest_exception",
                "publication_state": None,
                "chunks_indexed": 0,
            }
        raise


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 2},
    retry_backoff=True,
    retry_jitter=True,
)
def ingest_document_task(
    self,
    text: str,
    source_url: str,
    title: str,
    tags: Optional[list[str]] = None,
    max_accuracy: bool = False,
    job_id: str = None,
    speaker: str = "Unknown",
    assistant_slug: Optional[str] = None,
    qdrant_collection: Optional[str] = None,
    tenant_id: Optional[str] = None,
    require_governed: bool = False,
) -> dict[str, Any]:
    """Ingest already-extracted document text (e.g. an uploaded PDF or local transcript) through the
    full pipeline: hierarchical chunking, embed, Qdrant, RAPTOR, LightRAG, OKF.

    qdrant_collection: write to this collection instead of the live default —
    for isolated testing without touching what production chat retrieves from."""
    governed = settings.canonical_evidence_document_intake_enabled
    if require_governed != governed:
        raise RuntimeError("Document intake governance mismatch between dispatch and worker")
    if governed and (
        qdrant_collection is not None or not isinstance(tenant_id, str) or not tenant_id.strip()
    ):
        raise RuntimeError(
            "Governed document intake requires a tenant and forbids collection overrides"
        )

    logger.info(f"Ingesting uploaded document: {source_url} (Speaker: {speaker})")

    if job_id:
        update_job_progress(job_id, "running", progress_pct=10, worker_id=self.request.hostname)

    def progress_cb(msg: str, pct: float):
        if job_id:
            update_job_progress(job_id, "running", progress_pct=int(10 + pct * 80))

    import time as _time
    import uuid as _uuid

    from app.telemetry_db import log_ingestion_run

    run_id = str(_uuid.uuid4())
    start_ts = _time.time()

    def _record_run(norm_status: str, chunks_added: int = 0, error_log: str | None = None) -> None:
        duration_ms = int((_time.time() - start_ts) * 1000)
        try:
            self.run_async(
                log_ingestion_run(
                    {
                        "id": run_id,
                        "source": source_url,
                        "chunks_added": chunks_added,
                        "embedding_model": getattr(settings, "embedding_model", None),
                        "duration_ms": duration_ms,
                        "status": norm_status,
                        "error_log": error_log,
                    }
                )
            )
        except (RuntimeError, OSError, ValueError, TypeError) as telemetry_err:
            logger.debug("log_ingestion_run failed (non-fatal): %s", telemetry_err)

    try:
        from app.dependencies import get_container

        container = get_container()

        result = self.run_async(
            container.ingestion.ingest_raw_text(
                text=text,
                source_url=source_url,
                title=title,
                speaker=speaker or "Unknown",
                content_type="document",
                max_accuracy=max_accuracy,
                on_progress=progress_cb,
                tags=tags or ["general"],
                assistant_slug=assistant_slug,
                qdrant_collection=qdrant_collection,
                **({"tenant_id": tenant_id} if tenant_id else {}),
            )
        )

        if isinstance(result, dict) and result.get("status") == "error":
            raise RuntimeError(result.get("message", "Ingestion failed"))

        chunks_indexed = result.get("chunks_indexed", 0) if isinstance(result, dict) else 0
        raw_status = result.get("status", "ok") if isinstance(result, dict) else "ok"
        if raw_status in ("ok", "success"):
            norm_status = "ok"
        elif raw_status == "partial":
            norm_status = "partial"
        else:
            norm_status = "failed"
        _record_run(
            norm_status,
            chunks_added=chunks_indexed,
            error_log=(
                result.get("message") if norm_status != "ok" and isinstance(result, dict) else None
            ),
        )

        # Why: norm_status was only telemetry; a partial/failed result still marked the
        # job completed and returned success. Mirror the video task: record the
        # non-ok outcome on the job and return it invalidating caches only when something was indexed.
        if norm_status != "ok":
            if job_id:
                update_job_progress(
                    job_id,
                    "failed",
                    error_message=(
                        (result.get("message") if isinstance(result, dict) else None)
                        or f"Ingestion {raw_status}"
                    ),
                )
            # Why: partial members may already be live in the collection.
            if chunks_indexed:
                _invalidate_ingest_caches(container)
            return result

        if job_id:
            update_job_progress(
                job_id, "completed", progress_pct=100, chunks_indexed=chunks_indexed
            )

        # Skip live-cache invalidation for isolated-collection test writes —
        # they didn't touch what production chat actually retrieves from.
        if not qdrant_collection and (
            not isinstance(result, dict) or result.get("publication_state") != "pending_review"
        ):
            try:
                container.exact_cache.invalidate_all()
                container.semantic_cache.invalidate_all()
            except Exception as cache_e:
                logger.warning(f"Failed to invalidate cache: {cache_e}")

        return {
            "status": "success",
            "source_url": source_url,
            "indexing": {"count": chunks_indexed},
            "result": result,
        }
    except Exception as exc:
        logger.error(f"Document ingestion failed for {source_url}: {exc}")
        _record_run("failed", chunks_added=0, error_log=str(exc)[:500])
        if job_id:
            update_job_progress(job_id, "failed", error_message=str(exc))
        raise


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 2},
    retry_backoff=True,
    retry_jitter=True,
)
def ingest_playlist(
    self,
    playlist_url: str,
    language: str = "en",
    tags: Optional[list[str]] = None,
    job_id: str = None,
    max_accuracy: bool = True,
    assistant_slug: Optional[str] = None,
    tenant_id: str | None = None,
    require_governed: bool = False,
) -> dict[str, Any]:
    """Process a playlist: extract video URLs, create ingest_jobs for each, and chain them as a Celery chord."""
    _require_governed_caption_worker(require_governed, tenant_id)
    refusal = _youtube_ingestion_refusal(job_id)
    if refusal is not None:
        return refusal
    refusal = _source_url_refusal(playlist_url, job_id, youtube_only=True)
    if refusal is not None:
        return refusal
    from celery import chord

    from ingest.youtube_loader import get_playlist_video_urls
    from supabase import create_client

    logger.info(f"Extracting playlist videos for URL: {playlist_url}")
    if job_id:
        update_job_progress(job_id, "running", progress_pct=10, worker_id=self.request.hostname)

    self.update_state(state="STARTED", meta={"progress_pct": 5, "stage": "extracting_playlist"})

    videos = get_playlist_video_urls(playlist_url)
    if not videos:
        err_msg = "No videos found in playlist or failed to extract."
        logger.error(err_msg)
        if job_id:
            update_job_progress(job_id, "failed", error_message=err_msg)
        return {"status": "failed", "error": err_msg}

    # Governed playlists accept only strict single YouTube videos; any other URL rejects the whole
    # batch up front so no playlist/channel routing input reaches the child tasks.
    if require_governed:
        from ingest.pipeline import canonical_governed_video_id

        normalized_videos = []
        for video in videos:
            video_url = video.get("url") if isinstance(video, dict) else None
            video_id = canonical_governed_video_id(video_url)
            if video_id is None:
                message = "Governed playlist contained a non-video or invalid YouTube URL"
                logger.error(message)
                if job_id:
                    update_job_progress(job_id, "failed", error_message=message)
                return {"status": "rejected", "error": message, "processed": 0}
            normalized_videos.append(
                {**video, "url": f"https://www.youtube.com/watch?v={video_id}"}
            )
        videos = normalized_videos

    child_tasks = []
    supabase_client = None
    key = settings.supabase_service_key or settings.supabase_key
    if settings.supabase_url and key:
        try:
            supabase_client = create_client(settings.supabase_url, key)
        except Exception as e:
            logger.warning(f"Could not init Supabase in ingest_playlist: {e}")

    for _idx, video in enumerate(videos):
        child_job_id = None
        if supabase_client:
            try:
                resp = (
                    supabase_client.table("ingest_jobs")
                    .insert(
                        {
                            "source_url": video["url"],
                            "status": "pending",
                            "progress_pct": 0,
                        }
                    )
                    .execute()
                )
                if resp.data:
                    child_job_id = resp.data[0]["id"]
            except Exception as e:
                logger.warning(f"Failed to create child job record: {e}")

        metadata = {
            "title": video.get("title", "Unknown"),
            "speaker": video.get("speaker", "Unknown"),
            "topic": video.get("topic", "Spiritual"),
        }
        child_tasks.append(
            orchestrate_ingestion.signature(
                args=[video["url"]],
                kwargs={
                    "language": language,
                    "metadata": metadata,
                    "job_id": child_job_id,
                    "tags": tags,
                    "max_accuracy": max_accuracy,
                    "assistant_slug": assistant_slug,
                    **({"tenant_id": tenant_id} if tenant_id else {}),
                    "require_governed": require_governed,
                },
            )
        )

    callback = playlist_complete.s(
        playlist_url=playlist_url,
        parent_job_id=job_id,
        total_count=len(videos),
        require_governed=require_governed,
    )
    chord(child_tasks)(callback)

    return {
        "status": "queued",
        "video_count": len(videos),
        "message": f"Queued chord with {len(videos)} videos.",
    }


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 1},
)
def post_ingestion_maintenance(self, trigger: str = "playlist_complete") -> dict[str, Any]:
    """Dedup Neo4j entities and audit cross-store data quality after an ingestion batch.

    Runs scripts/ops/consolidate_entities.py (--execute) and ruthless_data_audit.py as
    subprocesses against the live env — same scripts previously run manually after each
    ingestion push. Fired once per playlist/batch completion, not per video: both scripts
    scan the whole graph, so running them after every single video would be wasteful.
    """
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    runs = {
        "consolidate_entities": [
            sys.executable,
            "scripts/ops/consolidate_entities.py",
            "--execute",
        ],
        "ruthless_data_audit": [sys.executable, "scripts/ops/ruthless_data_audit.py"],
    }
    results: dict[str, Any] = {}
    for name, cmd in runs.items():
        proc = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, timeout=900)
        results[name] = {
            "returncode": proc.returncode,
            "tail": proc.stdout[-3000:] or proc.stderr[-3000:],
        }
        if proc.returncode != 0:
            logger.warning(
                f"post_ingestion_maintenance: {name} exited {proc.returncode}: {proc.stderr[-1000:]}"
            )

    logger.info(f"post_ingestion_maintenance ({trigger}) complete: {results}")
    return results


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 2},
    retry_backoff=True,
    retry_jitter=True,
)
def playlist_complete(
    self,
    results,
    playlist_url: str,
    parent_job_id: str = None,
    total_count: int = 0,
    require_governed: bool = False,
) -> dict[str, Any]:
    """Called when all orchestrate_ingestion tasks in the playlist chord finish."""
    success_count = 0
    fail_count = 0
    rejected_count = 0
    indexed_chunks = 0
    published_success = False

    for r in results:
        if not r:
            fail_count += 1
            continue
        status = r.get("status")
        if status == "success":
            details = r.get("result")
            if require_governed and (
                not isinstance(details, dict)
                or details.get("publication_state") != "pending_review"
            ):
                fail_count += 1
                continue
            success_count += 1
            indexed_chunks += r.get("indexing", {}).get("count", 0)
            if (
                not isinstance(details, dict)
                or details.get("publication_state") != "pending_review"
            ):
                published_success = True
        elif status == "rejected":
            rejected_count += 1
            # Governed: a rejected child produced no pending-review release, so
            # it is a failed member of the batch, never a silent success.
            if require_governed:
                fail_count += 1
        else:
            fail_count += 1

    msg = f"Playlist ingestion completed: {success_count}/{total_count} succeeded, {rejected_count} rejected by quality gate, {fail_count} failed."
    logger.info(msg)

    if published_success:
        post_ingestion_maintenance.delay(trigger="playlist_complete")

    if require_governed:
        # Members that never reported (lost results) also count as failed.
        counted = success_count + fail_count
        if counted < total_count:
            fail_count += total_count - counted
        # Mixed batches must be "partial" and an all-bad batch "failed"; only a
        # fully pending-review batch may report success.
        if fail_count:
            batch_status = "partial" if success_count else "failed"
        else:
            batch_status = "success"
    else:
        # Why: restore the pre-governed semantics. Always "success" here made an admin
        # playlist with failed children mark the parent job completed with no error.
        batch_status = "success" if fail_count == 0 else "failed"

    if parent_job_id:
        # ingest_jobs has no "partial" state; explicit "failed" plus the message
        # keeps the parent from sticking in "running" and from reading as success.
        status_str = "completed" if batch_status == "success" else "failed"
        update_job_progress(
            parent_job_id,
            status_str,
            progress_pct=100,
            chunks_indexed=indexed_chunks,
            error_message=None if batch_status == "success" else msg,
        )

    return {
        "status": batch_status,
        "playlist_url": playlist_url,
        "total": total_count,
        "success": success_count,
        "rejected": rejected_count,
        "failed": fail_count,
        "chunks_indexed": indexed_chunks,
    }


# Guard shared by the playlist and child tasks: tenant isolation (explicit tenant) and the
# canonical-evidence intake flag must both hold on the worker that actually executes the task.
def _require_governed_caption_worker(require_governed: bool, tenant_id: str | None) -> None:
    """Refuse scheduled governed work on a worker with legacy settings."""
    if not require_governed:
        return
    if not settings.canonical_evidence_timed_caption_intake_enabled:
        raise RuntimeError(
            "Governed playlist task refused: worker canonical timed-caption intake is disabled"
        )
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise RuntimeError("Governed playlist task refused: explicit tenant_id is required")


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=RETRYABLE_INGEST_ERRORS,
    retry_kwargs={"max_retries": 2},
    retry_backoff=True,
    retry_jitter=True,
    name="tasks.ingest_tasks.ingest_first_person_video_task",
)
def ingest_first_person_video_task(
    self,
    video_url: str,
    job_id: Optional[str] = None,
    teacher_id: Optional[str] = "both",
    collection: Optional[str] = None,
    rights_cleared: bool = False,
) -> dict[str, Any]:
    """Execute distributed First-Person video ingestion in Celery worker.

    Runs Whisper large-v3, Parakeet, CTC forced alignment, and ECAPA speaker
    verification off the web request path.
    """
    logger.info(
        "Starting Celery First-Person video ingestion (job_id=%s)",
        sanitize_log_input(str(job_id or "")),
    )
    import uuid

    import redis

    from services.first_person_ingest_service import (
        FPJobStage,
        FPJobStatus,
        execute_first_person_video_ingestion,
        record_fp_job_progress,
    )

    actual_job_id = job_id or f"fp_ingest_{uuid.uuid4().hex[:12]}"
    redis_client = None
    try:
        if settings.redis_url:
            redis_client = redis.from_url(settings.redis_url, socket_timeout=3)
    except Exception as exc:
        logger.warning("Could not connect to Redis for FP ingest tracking (%s)", type(exc).__name__)

    record_fp_job_progress(
        redis_client=redis_client,
        job_id=actual_job_id,
        status=FPJobStatus.RUNNING,
        progress_pct=5,
        stage=FPJobStage.DOWNLOADING,
        video_url=video_url,
    )

    try:
        result = execute_first_person_video_ingestion(
            video_url=video_url,
            job_id=actual_job_id,
            teacher_id=teacher_id or "both",
            collection=collection,
            rights_cleared=rights_cleared,
            redis_client=redis_client,
        )

        # Invalidate exact and semantic caches so newly indexed teachings are immediately discoverable
        try:
            from app.dependencies import get_container

            container = get_container()
            container.exact_cache.invalidate_all()
            container.semantic_cache.invalidate_all()
        except Exception as cache_exc:
            logger.warning("Non-fatal: cache invalidation skipped (%s)", type(cache_exc).__name__)

        return result
    except Exception as exc:
        logger.error("First-Person ingestion task failed (error=%s)", type(exc).__name__)
        record_fp_job_progress(
            redis_client=redis_client,
            job_id=actual_job_id,
            status=FPJobStatus.FAILED,
            progress_pct=0,
            stage=FPJobStage.FAILED,
            error_message=str(exc)[:500],
            video_url=video_url,
        )
        raise


@celery_app.task(name="tasks.ingest_tasks.sweep_stale_ingest_jobs")
def sweep_stale_ingest_jobs(timeout_minutes: int = 45, client: Any = None) -> list[str]:
    """Sweep stuck running/processing ingest jobs whose heartbeat is older than timeout_minutes.

    Flips matching jobs to 'failed' with error message 'stale_worker_heartbeat_timeout'.
    Returns list of swept job IDs.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=timeout_minutes)

    if client is None:
        try:
            from app.config import settings

            if not settings.supabase_url or not settings.supabase_key:
                logger.warning("Supabase credentials not configured; skipping sweep")
                return []
            from supabase import create_client

            client = create_client(settings.supabase_url, settings.supabase_key)
        except Exception as e:
            logger.warning(f"Failed to initialize Supabase client for sweep: {e}")
            return []

    swept_job_ids = []
    try:
        # "Z" form, not isoformat()'s "+00:00": an unescaped "+" inside a PostgREST
        # `or=` expression decodes as a space and the request is rejected (the
        # outer except would then turn that into a silent no-op sweep).
        cutoff_z = cutoff.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        # Running/processing jobs with a stale heartbeat, OR a NULL heartbeat
        # (worker died before its first beat; `NULL < cutoff` is NULL, so a plain
        # .lt() never sees it) whose created_at is itself older than the cutoff.
        resp = (
            client.table("ingest_jobs")
            .select("id, status, heartbeat_at, started_at, created_at")
            .in_("status", ["running", "processing"])
            .or_(f"heartbeat_at.lt.{cutoff_z},and(heartbeat_at.is.null,created_at.lt.{cutoff_z})")
            .execute()
        )
        stale_jobs = resp.data or []

        now_iso = datetime.now(UTC).isoformat()
        for job in stale_jobs:
            job_id = job.get("id")
            if not job_id:
                continue
            try:
                client.table("ingest_jobs").update(
                    {
                        "status": "failed",
                        "error_message": "stale_worker_heartbeat_timeout",
                        "completed_at": now_iso,
                        "updated_at": now_iso,
                    }
                ).eq("id", job_id).execute()
                swept_job_ids.append(str(job_id))
            except Exception as job_err:
                # One bad row must not leave the remaining stale jobs unswept.
                logger.warning(f"Failed to sweep ingest job {job_id}: {job_err}")

        if swept_job_ids:
            logger.info(f"Swept {len(swept_job_ids)} stale ingest jobs: {swept_job_ids}")
    except Exception as e:
        logger.warning(f"Error sweeping stale ingest jobs: {e}")

    return swept_job_ids
