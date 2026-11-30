"""Celery task: extract OKF entries from Qdrant, Neo4j, and LightRAG via LLM.

Routed to the `okf` queue. Calls scripts.extract_okf_from_stores.extract_okf.
Triggered by ingestion hook (fire-and-forget) or admin UI (future).

ponytail: thin wrapper — all logic lives in the extraction script. Celery just
schedules the async call in a worker thread.
"""

from __future__ import annotations

import asyncio
import concurrent.futures as _cf
import logging
import time as _time
import uuid as _uuid

from celery_config import celery_app
from tasks.worker_loop import run_in_worker_loop

logger = logging.getLogger(__name__)


def _run_coro_sync(coro, *, timeout: float = 120.0):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        with _cf.ThreadPoolExecutor(max_workers=1) as _pool:
            return _pool.submit(asyncio.run, coro).result(timeout=timeout)
    return run_in_worker_loop(coro)


def _log_okf_extract_run(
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

        _run_coro_sync(
            log_ingestion_run(
                {
                    "id": run_id,
                    "source": source,
                    "chunks_added": chunks_added,
                    "duration_ms": duration_ms,
                    "status": status,
                    "error_log": error_log,
                }
            ),
            timeout=10.0,
        )
    except (RuntimeError, OSError, ValueError, TypeError) as telemetry_err:
        logger.debug("log_ingestion_run failed for okf extract (non-fatal): %s", telemetry_err)


@celery_app.task(bind=True, name="tasks.okf_extract_tasks.extract_okf_entries")
def extract_okf_entries(
    self,
    *,
    target_topic: str | None = None,
    target_video_id: str | None = None,
    limit: int = 20,
    auto_approve: bool = False,
    chunk_limit: int | None = None,
) -> dict:
    """Extract OKF entries from knowledge stores via LLM synthesis.

    Args:
        target_topic: Specific topic to extract (e.g. 'beautiful state')
        target_video_id: Extract from a single YouTube video
        limit: Max topic clusters to process
        auto_approve: Write directly to memory/okf/ and compile
        chunk_limit: Max Qdrant chunks to scan

    Returns:
        Dict with 'status', 'entries_written', 'paths', 'mode' (staging|approved).
    """
    run_id = str(_uuid.uuid4())
    start_ts = _time.time()
    source_label = f"okf:extract:{target_topic or target_video_id or 'all'}"
    try:
        import sys
        from pathlib import Path

        _base = Path(__file__).resolve().parent.parent
        if str(_base) not in sys.path:
            sys.path.insert(0, str(_base))

        from scripts.extract_okf_from_stores import extract_okf

        paths = _run_coro_sync(
            extract_okf(
                target_topic=target_topic,
                target_video_id=target_video_id,
                limit=limit,
                auto_approve=auto_approve,
                chunk_limit=chunk_limit,
            ),
            timeout=120.0,
        )

        mode = "approved" if auto_approve else "staging"
        _log_okf_extract_run(
            run_id=run_id,
            source=source_label,
            chunks_added=len(paths),
            duration_ms=int((_time.time() - start_ts) * 1000),
            status="ok",
        )
        logger.info(
            "OKF extraction via Celery: %d entries → %s",
            len(paths),
            mode,
        )
        return {
            "status": "ok",
            "entries_written": len(paths),
            "paths": [str(p) for p in paths],
            "mode": mode,
        }
    except Exception as exc:
        logger.exception("OKF extraction failed")
        _log_okf_extract_run(
            run_id=run_id,
            source=source_label,
            chunks_added=0,
            duration_ms=int((_time.time() - start_ts) * 1000),
            status="failed",
            error_log=str(exc)[:500],
        )
        # ponytail: retry once with backoff — transient LLM/Qdrant failures
        # recover quickly; permanent failures (no data) don't retry
        if "No Qdrant chunks available" not in str(exc):
            self.retry(exc=exc, countdown=30, max_retries=1)
        return {"status": "error", "error": str(exc)}
