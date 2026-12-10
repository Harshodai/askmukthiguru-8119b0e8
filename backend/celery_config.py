"""Celery Configuration for Mukthi Guru.

Distributed task queue for ingestion pipeline:
  - ingestion: full pipeline orchestration
  - okf: OKF knowledge extraction

Requires Redis (already in docker-compose.yml) as broker + backend.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

_BACKEND_ROOT = str(Path(__file__).resolve().parent)
if _BACKEND_ROOT not in sys.path:
    sys.path.insert(0, _BACKEND_ROOT)

# Apply thread-count caps (OMP/MKL/BLIS/OpenBLAS) before any heavy import.
# configure_threading() is also called from app/main.py for the uvicorn process;
# this copy covers the Celery worker process path. Idempotent — safe to call twice.
from app.core.threading_config import configure_threading

configure_threading()

from celery import Celery
from kombu import Exchange, Queue


def _derive_celery_url(base_url: str) -> str:
    """Ensure Celery uses DB 1 if default DB 0 was supplied in REDIS_URL."""
    if "@" in base_url:
        prefix = "rediss://" if base_url.startswith("rediss://") else "redis://"
        parts = base_url.split("@", 1)
        auth_part = parts[0].replace(prefix, "")
        if ":" in auth_part:
            username, password = auth_part.split(":", 1)
            if username == "default":
                base_url = f"{prefix}:{password}@{parts[1]}"
    if base_url.endswith("/0"):
        return base_url[:-2] + "/1"
    return base_url


CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL") or _derive_celery_url(
    os.environ.get("REDIS_URL", "redis://localhost:6379/1")
)
REDIS_URL = CELERY_BROKER_URL

# Local dev: run .delay() calls synchronously in the backend process itself,
# no separate celery-worker container needed. Off by default -- Railway
# production still wants the real async worker split.
CELERY_TASK_ALWAYS_EAGER = os.environ.get("CELERY_TASK_ALWAYS_EAGER", "false").lower() == "true"


celery_app = Celery(
    "mukthi_guru",
    broker=CELERY_BROKER_URL,
    backend=CELERY_BROKER_URL,
    include=[
        "tasks.ingest_tasks",
        "tasks.layered_memory_tasks",
        "tasks.memory_outbox_tasks",
        "tasks.evidence_outbox_tasks",
        "tasks.editorial_media_tasks",
        "tasks.okf_extract_tasks",
        "tasks.okf_compile_tasks",
        "tasks.cancel_flow_tasks",
        "tasks.contextual_reingest_task",
        "tasks.cache_maintenance_tasks",
        "tasks.retention_tasks",
        "tasks.event_media_tasks",
        "tasks.celery_metrics",
        "tasks.web_ingest_tasks",
        "tasks.whatsapp_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_always_eager=CELERY_TASK_ALWAYS_EAGER,
    task_eager_propagates=CELERY_TASK_ALWAYS_EAGER,
    # Recycle ingestion children both by task count and RSS. Celery expects
    # this value in kilobytes; 1.5 GB bounds model/client high-water marks
    # without affecting the parent worker process.
    worker_max_tasks_per_child=10,
    worker_max_memory_per_child=1_500_000,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": 3600},
    task_track_started=True,
    task_soft_time_limit=1800,
    task_time_limit=2400,
    # True: with task_acks_late=True, acknowledge exhausted-retry tasks so they are
    # not redelivered indefinitely. Transient worker crashes are handled by
    # task_reject_on_worker_lost=True; transient errors are retried via autoretry_for.
    # NOTE: This option is deprecated in Celery 6.0 — remove when upgrading.
    task_acks_on_failure_or_timeout=True,
    # Celery Beat — daily dispatch of due win-back emails (Task B3a).
    beat_schedule={
        "dispatch-due-win-back-emails": {
            "task": "tasks.cancel_flow_tasks.dispatch_due_win_back_emails",
            "schedule": 86400.0,  # every 24h
        },
        "process-batched-layered-memories": {
            "task": "tasks.layered_memory_tasks.process_batched_memories",
            "schedule": 300.0,  # every 5 minutes
        },
        "drain-memory-outbox": {
            "task": "tasks.memory_outbox_tasks.drain_memory_outbox",
            "schedule": 60.0,
        },
        "drain-evidence-outbox": {
            "task": "tasks.evidence_outbox_tasks.drain_evidence_outbox",
            "schedule": 60.0,
        },
        "drain-editorial-render": {
            "task": "tasks.editorial_media_tasks.drain_editorial_render",
            "schedule": 30.0,
        },
        # dry_run=False is safe by default: run_editorial_media_retention returns "disabled"
        # unless EDITORIAL_MEDIA_RETENTION_ENABLED is on, so this schedules nothing destructive.
        "cleanup-editorial-media-artifacts": {
            "task": "tasks.editorial_media_tasks.cleanup_editorial_media_artifacts",
            "schedule": 3600.0,
            "kwargs": {"dry_run": False},
        },
        "prune-semantic-cache": {
            "task": "tasks.cache_maintenance_tasks.prune_semantic_cache",
            "schedule": 3600.0,  # hourly -- semantic_cache_ttl is 7 days, no need to run more often
        },
        "purge-ended-event-media": {
            "task": "tasks.event_media_tasks.purge_ended_event_media",
            "schedule": 3600.0,  # hourly: event audio/video is removed after the event ends
        },
        "cleanup-retention-data": {
            "task": "tasks.retention_tasks.cleanup_retention_data",
            "schedule": 86400.0,  # every 24h
        },
        "sweep-stale-ingest-jobs": {
            "task": "tasks.ingest_tasks.sweep_stale_ingest_jobs",
            "schedule": 300.0,  # every 5 minutes
        },
        # NEW-OPS-7: proves beat dispatches and a worker runs. Read as
        # celery_beat_last_tick_timestamp_seconds (app/ops_gauges.py).
        "beat-heartbeat": {
            "task": "tasks.celery_metrics.beat_heartbeat",
            "schedule": 30.0,
        },
    },
)

# Queue routing by task type
task_queues = (
    Queue("ingestion", Exchange("ingestion"), routing_key="ingestion"),
    Queue("okf", Exchange("ingestion"), routing_key="okf"),
    Queue("memory", Exchange("memory"), routing_key="memory"),
    Queue("editorial", Exchange("editorial"), routing_key="editorial"),
    # Untrusted-fetch role (OPEN-ENG-37): the only queue whose tasks may touch yt-dlp, caption or
    # page fetches. Only a worker on the isolated network (gateway-only egress) consumes it.
    Queue("ingest_untrusted", Exchange("ingest_untrusted"), routing_key="ingest_untrusted"),
)

celery_app.conf.task_queues = task_queues

# Connect trace-context/correlation-id propagation (26.9.3). Imported here, not in a task
# module, so the API and beat processes (which only publish) get the publish-side hook too.
from celery.signals import worker_process_init  # noqa: E402

import app.workflow_telemetry  # noqa: E402,F401
from app.observability import init_worker_observability  # noqa: E402

# Install the TracerProvider in each worker child (26.9.3). Without it workflow_telemetry's
# spans are no-ops in a deployed worker; the helper reuses the API's config path and never raises.
worker_process_init.connect(init_worker_observability, weak=False)

celery_app.conf.task_routes = {
    "tasks.ingest_tasks.orchestrate_ingestion": {"queue": "ingest_untrusted"},
    "tasks.ingest_tasks.ingest_document_task": {"queue": "ingestion"},
    "tasks.ingest_tasks.ingest_book_task": {"queue": "ingestion"},
    "tasks.ingest_tasks.post_ingestion_maintenance": {"queue": "ingestion"},
    # Both fetch attacker-influenceable content (yt-dlp download + ffmpeg/Whisper on the media;
    # httpx page fetch + HTML parse), so they belong with the other untrusted-fetch tasks. Left
    # unrouted they landed on the default `celery` queue, which the general worker drains with
    # full egress and secrets. tests/test_worker_queue_config.py pins this list.
    "tasks.ingest_tasks.ingest_first_person_video_task": {"queue": "ingest_untrusted"},
    "tasks.web_ingest_tasks.ingest_url_task": {"queue": "ingest_untrusted"},
    "tasks.ingest_tasks.ingest_playlist": {"queue": "ingest_untrusted"},
    "tasks.contextual_reingest_task.contextual_reingest": {"queue": "ingest_untrusted"},
    "tasks.contextual_reingest_task.contextual_reingest_dry_run": {"queue": "ingest_untrusted"},
    "tasks.ingest_tasks.playlist_complete": {"queue": "ingestion"},
    "tasks.ingest_tasks.sweep_stale_ingest_jobs": {"queue": "ingestion"},
    "tasks.okf_compile_tasks.compile_okf_index": {"queue": "okf"},
    "tasks.okf_extract_tasks.extract_okf_entries": {"queue": "okf"},
    "tasks.editorial_media_tasks.drain_editorial_render": {"queue": "editorial"},
    "tasks.editorial_media_tasks.cleanup_editorial_media_artifacts": {"queue": "editorial"},
    "tasks.memory_outbox_tasks.drain_memory_outbox": {"queue": "memory"},
    "tasks.evidence_outbox_tasks.drain_evidence_outbox": {"queue": "ingestion"},
    "tasks.layered_memory_tasks.process_batched_memories": {"queue": "memory"},
    "tasks.whatsapp_tasks.process_whatsapp_turn_task": {"queue": "memory"},
    "tasks.celery_metrics.beat_heartbeat": {"queue": "memory"},
}


@celery_app.task(bind=True)
def health_check(self) -> dict:
    return {
        "status": "healthy",
        "worker": self.request.hostname,
        "broker": REDIS_URL,
    }


# ---- Ingest job progress tracking (PostgreSQL via Supabase) ----


def update_job_progress(
    job_id: str,
    status: str,
    progress_pct: int = 0,
    chunks_indexed: int = 0,
    error_message: str = None,
    worker_id: str = None,
    heartbeat_at: Any = None,
    updated_at: Any = None,
    attempt: int = None,
    source_identity: str = None,
) -> None:
    """Update ingest_jobs row. Best-effort — failures are logged, not raised."""
    try:
        from app.config import settings
        from services.ingestion_tracker import _format_timestamp

        if not settings.supabase_url or not settings.supabase_key:
            return
        from supabase import create_client

        client = create_client(settings.supabase_url, settings.supabase_key)

        updates: dict[str, Any] = {
            "status": status,
            "progress_pct": progress_pct,
            "chunks_indexed": chunks_indexed,
        }
        if status == "running" and progress_pct == 0:
            updates["started_at"] = "now()"
        if status in ("completed", "failed"):
            updates["completed_at"] = "now()"
        if error_message:
            updates["error_message"] = error_message
        if worker_id:
            updates["worker_id"] = worker_id
        if attempt is not None:
            updates["attempt"] = attempt
        if source_identity is not None:
            updates["source_identity"] = source_identity

        if heartbeat_at is not None:
            updates["heartbeat_at"] = _format_timestamp(heartbeat_at)
        elif status in ("running", "processing"):
            updates["heartbeat_at"] = _format_timestamp(None)

        if updated_at is not None:
            updates["updated_at"] = _format_timestamp(updated_at)
        else:
            updates["updated_at"] = _format_timestamp(None)

        client.table("ingest_jobs").update(updates).eq("id", job_id).execute()
    except Exception as e:
        # Don't fail the task — progress tracking is non-critical
        import logging

        logging.getLogger(__name__).warning(f"Job progress update failed for {job_id}: {e}")


def retry_backoff(self, exc: Exception) -> None:
    """Exponential backoff: 2^retry * base_delay (30s max)."""
    delay = min(2**self.request.retries * 5, 30)
    raise self.retry(exc=exc, countdown=delay)
