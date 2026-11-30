"""Celery task: recompile the OKF compiled index from memory/okf/ markdown.

Routed to the `okf` queue. Reuses services.memory.compiler.compile_okf — no
re-implementation. Triggered by the admin UI (POST /api/admin/okf/compile) or
by a watchdog watcher (future)."""

from __future__ import annotations

import asyncio
import concurrent.futures as _cf
import json
import logging
import time as _time
import uuid as _uuid
from pathlib import Path

from celery_config import celery_app
from services.memory.compiler import compile_okf
from tasks.worker_loop import run_in_worker_loop

logger = logging.getLogger(__name__)


def _log_okf_compile_run(
    *, run_id: str, chunks_added: int, duration_ms: int, status: str, error_log: str | None = None
) -> None:
    try:
        from app.config import settings
        from app.telemetry_db import log_ingestion_run

        coro = log_ingestion_run(
            {
                "id": run_id,
                "source": "okf:compile",
                "chunks_added": chunks_added,
                "embedding_model": getattr(settings, "embedding_model", None),
                "duration_ms": duration_ms,
                "status": status,
                "error_log": error_log,
            }
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            with _cf.ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(asyncio.run, coro).result(timeout=10)
        else:
            run_in_worker_loop(coro)
    except (RuntimeError, OSError, ValueError, TypeError) as telemetry_err:
        logger.debug("log_ingestion_run failed for okf compile (non-fatal): %s", telemetry_err)


@celery_app.task(bind=True, name="tasks.okf_compile_tasks.compile_okf_index")
def compile_okf_index(self) -> dict:
    """Rebuild memory/okf/compiled.json from the OKF markdown entries.

    Returns the compiled index path. Idempotent — safe to re-run on change.
    """
    run_id = str(_uuid.uuid4())
    start_ts = _time.time()
    try:
        path = compile_okf()
        compiled_count = 0
        try:
            compiled_path = Path(path)
            if compiled_path.is_file():
                payload = json.loads(compiled_path.read_text(encoding="utf-8"))
                entries = payload.get("entries") if isinstance(payload, dict) else None
                if isinstance(entries, list):
                    compiled_count = len(entries)
        except (OSError, ValueError, TypeError):
            compiled_count = 0
        _log_okf_compile_run(
            run_id=run_id,
            chunks_added=compiled_count,
            duration_ms=int((_time.time() - start_ts) * 1000),
            status="ok",
        )
        logger.info("OKF compiled via Celery: %s", path)
        return {"status": "ok", "path": str(path), "entries_compiled": compiled_count}
    except Exception as exc:  # ponytail: surface error to caller, no silent swallow
        logger.exception("OKF compile failed")
        _log_okf_compile_run(
            run_id=run_id,
            chunks_added=0,
            duration_ms=int((_time.time() - start_ts) * 1000),
            status="failed",
            error_log=str(exc)[:500],
        )
        self.retry(exc=exc, countdown=10, max_retries=2)
