"""Celery entry point for lease-backed editorial video jobs and safe retention cleanup."""

from __future__ import annotations

import logging
from typing import Any

from app.config import settings
from app.workflow_telemetry import EVENTS, record_event, workflow_span
from celery_config import celery_app
from services.editorial.artifact_store import artifact_store_problem

logger = logging.getLogger(__name__)


@celery_app.task(
    name="tasks.editorial_media_tasks.drain_editorial_render",
    soft_time_limit=225,
    time_limit=255,
)
def drain_editorial_render() -> str:
    # Fail closed and loud: an s3 store with no bucket would render files nobody can serve.
    store_problem = artifact_store_problem(settings)
    if store_problem:
        logger.warning("Editorial render disabled: %s", store_problem)
    if store_problem or not (settings.editorial_media_root or "").strip():
        record_event("editorial_render", "disabled")
        return "disabled"

    from app.telemetry_db import _get_client
    from services.editorial.media_render import (
        EditorialMediaStore,
        editorial_media_root,
        run_one_render,
    )

    # Why wrap here: run_one_render lives in the editorial services module (another
    # lane's file). Its return value is already the bounded outcome vocabulary, so the
    # worker boundary can count claim/render/finish outcomes without editing it.
    with workflow_span("editorial_render.run", workflow="editorial_render") as span:
        try:
            outcome = run_one_render(EditorialMediaStore(_get_client()), editorial_media_root())
        except Exception:
            record_event("editorial_render", "error")
            raise
        span.set_attribute("workflow.outcome", outcome)
    # The render has already committed here. record_event raises on an unknown label, which
    # would mark a finished task failed and invite a retry, so map it to "error" and log it.
    if outcome not in EVENTS:
        logger.warning("editorial render returned unknown outcome %r; counted as error", outcome)
        record_event("editorial_render", "error")
    else:
        record_event("editorial_render", outcome)
    return outcome


@celery_app.task(
    name="tasks.editorial_media_tasks.cleanup_editorial_media_artifacts",
    soft_time_limit=120,
    time_limit=150,
)
def cleanup_editorial_media_artifacts(*, dry_run: bool = True) -> dict[str, Any]:
    store_problem = artifact_store_problem(settings)
    if store_problem:
        return {"status": "disabled", "reason": store_problem, "dry_run": dry_run}
    if not (settings.editorial_media_root or "").strip():
        return {"status": "disabled", "reason": "media_root_unconfigured", "dry_run": dry_run}

    from app.telemetry_db import _get_client
    from services.editorial.media_render import EditorialMediaStore, editorial_media_root
    from services.editorial.media_retention import (
        EditorialMediaRetentionPolicy,
        run_editorial_media_retention,
    )

    policy = EditorialMediaRetentionPolicy.from_settings()
    media_store = EditorialMediaStore(_get_client())
    result = run_editorial_media_retention(
        media_store, editorial_media_root(), policy=policy, dry_run=dry_run
    )
    if settings.editorial_artifact_store == "s3":
        # Rendered files live in the bucket, so expired artifacts are removed there too, under
        # the same enabled flag / dry-run default (the local pass above only sees staging).
        from services.editorial.artifact_store import get_artifact_store
        from services.editorial.media_retention import run_editorial_media_retention_s3

        result["bucket"] = run_editorial_media_retention_s3(
            media_store, get_artifact_store(), policy=policy, dry_run=dry_run
        )
    return result
