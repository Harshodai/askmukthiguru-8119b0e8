"""Real Celery worker with synthetic, versioned page responses for URL intake."""

from __future__ import annotations

import os
from urllib.parse import urlsplit


def _validate_runtime() -> None:
    if os.environ.get("WEB_INGEST_BROKER_INTEGRATION") != "1":
        raise RuntimeError("fixture worker requires WEB_INGEST_BROKER_INTEGRATION=1")
    if os.environ.get("IS_PRODUCTION", "").lower() != "false":
        raise RuntimeError("fixture worker requires IS_PRODUCTION=false")
    expected_databases = {"CELERY_BROKER_URL": "5", "REDIS_URL": "15"}
    for name, database in expected_databases.items():
        parts = urlsplit(os.environ.get(name, ""))
        if (
            parts.scheme != "redis"
            or parts.hostname != "redis-test"
            or str(parts.port) != "6379"
            or parts.path != f"/{database}"
            or parts.query
            or parts.username
            or parts.password
        ):
            raise RuntimeError(f"fixture worker refused unexpected {name}")
    if os.environ.get("SUPABASE_URL") != "http://web-ingest-gateway:8000":
        raise RuntimeError("fixture worker refused unexpected PostgREST gateway")
    if os.environ.get("QDRANT_URL") != "http://qdrant:6333":
        raise RuntimeError("fixture worker refused unexpected Qdrant endpoint")


def _install_page_fixture() -> None:
    from redis import Redis

    from app.config import settings
    from ingestion import web_ingest_pipeline
    from tasks import web_ingest_tasks

    redis = Redis.from_url(os.environ["CELERY_BROKER_URL"])
    version_key = os.environ["WEB_INGEST_FIXTURE_VERSION_KEY"]
    fail_next_key = os.environ["WEB_INGEST_FIXTURE_FAIL_NEXT_KEY"]
    attempt_key = os.environ["WEB_INGEST_FIXTURE_ATTEMPT_KEY"]

    async def fetch_document(url: str, *, mode: str = "auto"):
        del mode
        if url != "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ":
            raise RuntimeError("fixture worker received an unexpected URL")
        redis.incr(attempt_key)
        if redis.getdel(fail_next_key):
            raise TimeoutError("synthetic first-attempt page fetch failure")
        version = (redis.get(version_key) or b"v1").decode("ascii")
        text = {
            "v1": "Observe the mind without division. Quiet attention brings clarity.",
            "v2": "Observe the mind without division. Quiet attention opens into stillness.",
        }.get(version)
        if text is None:
            raise RuntimeError("fixture worker received an unknown page version")
        return web_ingest_pipeline.IngestedDoc(
            url=url,
            title=f"Synthetic teaching page {version}",
            text=text,
        )

    web_ingest_pipeline.fetch_document = fetch_document
    # Keep the task's transient retry short while preserving real broker retry semantics.
    web_ingest_tasks.ingest_url_task.default_retry_delay = 1
    settings.canonical_evidence_document_intake_enabled = True


def main() -> None:
    _validate_runtime()
    _install_page_fixture()
    from celery_config import celery_app

    celery_app.worker_main(
        [
            "worker",
            "--pool=solo",
            # ingest_url_task routes to ingest_untrusted since OPEN-ENG-37 (2026-12-07); without it
            # the dispatch gate finds no consumer and the API answers 503.
            "--queues=celery,ingestion,ingest_untrusted",
            "--loglevel=info",
            "--hostname=web-ingest-fixture@%h",
        ]
    )


if __name__ == "__main__":
    main()
