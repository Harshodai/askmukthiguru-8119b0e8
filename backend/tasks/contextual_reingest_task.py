"""Celery task for contextual re-ingestion of spiritual_wisdom into _contextual."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from celery import Task

from celery_config import celery_app, update_job_progress
from tasks.worker_loop import run_in_worker_loop, worker_loop

logger = logging.getLogger(__name__)


class AsyncTask(Task):
    """Async helper for Celery tasks — mirrors tasks.ingest_tasks.AsyncTask."""

    _loop: Optional[asyncio.AbstractEventLoop] = None

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        job_id = kwargs.get("job_id") if kwargs else None
        if job_id:
            update_job_progress(job_id, "failed", error_message=str(exc))
        super().on_failure(exc, task_id, args, kwargs, einfo)

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        # T7-02 (CQ-011): one loop per worker process, shared by every task class.
        loop = worker_loop()
        asyncio.set_event_loop(loop)
        return loop

    def run_async(self, coro):
        return run_in_worker_loop(coro)


@celery_app.task(
    base=AsyncTask,
    bind=True,
    autoretry_for=(Exception,),
    retry_kwargs={"max_retries": 2},
    retry_backoff=True,
    retry_jitter=True,
    queue="ingest_untrusted",
)
def contextual_reingest(
    self,
    source_url: Optional[str] = None,
    limit: Optional[int] = None,
    skip_processed: bool = True,
    job_id: Optional[str] = None,
) -> dict[str, Any]:
    """Re-ingest existing source(s) into the contextual Qdrant collection."""
    self.update_state(state="STARTED", meta={"stage": "contextual_reingest"})
    if job_id:
        update_job_progress(job_id, "running", progress_pct=10)

    try:
        from ingest.contextual_reingest import ContextualReingestEngine

        engine = ContextualReingestEngine()
        result = self.run_async(
            engine.reingest(
                source_url=source_url,
                limit=limit,
                skip_processed=skip_processed,
            )
        )
        if job_id:
            update_job_progress(
                job_id,
                "completed",
                progress_pct=100,
                chunks_indexed=result.get("chunks_written", 0),
            )
        self.update_state(state="SUCCESS", meta=result)
        return result
    except Exception as exc:
        logger.exception("contextual_reingest task failed")
        if job_id:
            update_job_progress(job_id, "failed", error_message=str(exc))
        raise
    finally:
        _release_reingest_lock()


@celery_app.task(
    base=AsyncTask,
    bind=True,
    queue="ingest_untrusted",
)
def contextual_reingest_dry_run(
    self,
    source_url: Optional[str] = None,
    limit: int = 1,
) -> dict[str, Any]:
    """Dry-run preview for contextual re-ingestion."""
    self.update_state(state="STARTED", meta={"stage": "contextual_reingest_dry_run"})
    try:
        from ingest.contextual_reingest import ContextualReingestEngine

        engine = ContextualReingestEngine()
        result = self.run_async(engine.dry_run(source_url=source_url, limit=limit))
        self.update_state(state="SUCCESS", meta=result)
        return result
    except Exception:
        logger.exception("contextual_reingest_dry_run task failed")
        raise


def _release_reingest_lock() -> None:
    """Release the Redis lock so the next contextual re-ingest can start.

    Called from the task's ``finally`` block so the lock is freed on
    success, failure, or hard crash (as long as the process is running).
    The API handler also releases the lock on dispatch failure, so the
    two paths together guarantee the lock never outlives its task.
    """
    try:
        import redis as _sync_redis

        from app.config import settings

        _r = _sync_redis.from_url(settings.redis_url)
        _r.delete("contextual_reingest:running")
        _r.close()
    except Exception:
        logger.warning("Failed to release contextual re-ingest lock from task", exc_info=True)


if __name__ == "__main__":
    print("Contextual re-ingest Celery tasks registered")
