"""Celery entry point for lease-backed editorial video jobs and safe retention cleanup."""

from __future__ import annotations

from typing import Any

from app.config import settings
from celery_config import celery_app


@celery_app.task(
    name="tasks.editorial_media_tasks.drain_editorial_render",
    soft_time_limit=225,
    time_limit=255,
)
def drain_editorial_render() -> str:
    if not (settings.editorial_media_root or "").strip():
        return "disabled"

    from app.telemetry_db import _get_client
    from services.editorial.media_render import (
        EditorialMediaStore,
        editorial_media_root,
        run_one_render,
    )

    return run_one_render(EditorialMediaStore(_get_client()), editorial_media_root())


@celery_app.task(
    name="tasks.editorial_media_tasks.cleanup_editorial_media_artifacts",
    soft_time_limit=120,
    time_limit=150,
)
def cleanup_editorial_media_artifacts(*, dry_run: bool = True) -> dict[str, Any]:
    if not (settings.editorial_media_root or "").strip():
        return {"status": "disabled", "reason": "media_root_unconfigured", "dry_run": dry_run}

    from app.telemetry_db import _get_client
    from services.editorial.media_render import EditorialMediaStore, editorial_media_root
    from services.editorial.media_retention import (
        EditorialMediaRetentionPolicy,
        run_editorial_media_retention,
    )

    policy = EditorialMediaRetentionPolicy.from_settings()
    return run_editorial_media_retention(
        EditorialMediaStore(_get_client()),
        editorial_media_root(),
        policy=policy,
        dry_run=dry_run,
    )
