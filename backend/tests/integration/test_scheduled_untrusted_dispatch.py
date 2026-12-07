"""Real APScheduler -> Redis -> isolated Celery worker, with synthetic sources."""

import asyncio
import os
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from qdrant_client import QdrantClient, models
from redis import Redis

pytestmark = pytest.mark.skipif(
    os.environ.get("CAPTION_BROKER_INTEGRATION") != "1", reason="Disposable broker role only"
)


@pytest.mark.asyncio
async def test_real_scheduler_dispatches_once_to_isolated_queue(monkeypatch):
    from app.config import settings
    from celery_config import celery_app
    from infrastructure import scheduler as weekly

    assert os.environ.get("IS_PRODUCTION", "").lower() == "false"
    assert urlsplit(settings.redis_url).hostname == "redis-test"
    assert urlsplit(os.environ["CELERY_BROKER_URL"]).hostname == "redis-test"
    assert settings.qdrant_url == "http://qdrant:6333"
    assert settings.canonical_evidence_collection == "governed_evidence_real_broker"
    monkeypatch.setattr(settings, "enable_scheduled_youtube_sync", True)
    monkeypatch.setattr(
        settings,
        "scheduled_youtube_sync_playlist_url",
        "https://www.youtube.com/playlist?list=PLRealBrokerFixture",
    )
    monkeypatch.setattr(settings, "scheduled_youtube_sync_tenant_id", "scheduler-fixture-tenant")
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    broker = Redis.from_url(os.environ["CELERY_BROKER_URL"], decode_responses=True)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    claim = f"scheduler:youtube-sync:slot:{weekly._schedule_slot()}"
    reports = "caption-broker-fixture:execution-workers"
    broker.delete(reports, "caption-broker-fixture:retry-count")
    redis.delete(claim)
    qdrant = QdrantClient(url=settings.qdrant_url)
    qdrant.create_collection(
        settings.canonical_evidence_collection,
        vectors_config={
            "passage_dense": models.VectorParams(
                size=settings.embedding_dimension, distance=models.Distance.COSINE
            )
        },
    )
    events = []
    weekly.scheduler.add_listener(events.append, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    try:
        # start_scheduler registers the production cron job. Advance only next_run_time;
        # trigger and job function remain the production ones.
        weekly.start_scheduler()
        job = weekly.scheduler.get_job("weekly_youtube_sync")
        assert str(job.trigger) == "cron[day_of_week='sun', hour='2', minute='0']"
        for count in (1, 2):
            job.modify(next_run_time=datetime.now(UTC))
            for _ in range(150):
                if len(events) >= count:
                    break
                await asyncio.sleep(0.1)
            assert len(events) == count and not events[-1].exception

        for _ in range(1200):
            executions = broker.lrange(reports, 0, -1)
            if len(executions) >= 3:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(2)
        executions = broker.lrange(reports, 0, -1)
        playlist = [v for v in executions if ".ingest_playlist:" in v]
        video = [v for v in executions if ".orchestrate_ingestion:" in v]
        assert len(playlist) == 1 and len(video) == 2 and video[0] == video[1], executions
        assert all(":caption-fixture@" in v for v in executions), executions
        assert redis.get(claim) == f"queued:weekly-youtube-sync-{weekly._schedule_slot()}"
        assert broker.llen("ingest_untrusted") == 0
        snapshots = celery_app.control.inspect(timeout=2)
        for state in (snapshots.active(), snapshots.reserved()):
            assert state and any("caption-fixture@" in name for name in state)
            assert not any(
                task.get("name")
                in {
                    "tasks.ingest_tasks.ingest_playlist",
                    "tasks.ingest_tasks.orchestrate_ingestion",
                }
                for tasks in state.values()
                for task in tasks
            )
    finally:
        weekly.shutdown_scheduler()
        weekly.scheduler.remove_listener(events.append)
        qdrant.delete_collection(settings.canonical_evidence_collection)
        qdrant.close()
        redis.close()
        broker.close()
