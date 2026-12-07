"""Real Celery worker for the governed weekly playlist journey.

REAL here: Redis broker, Celery chord/queues, the actual ``ingest_playlist``,
``orchestrate_ingestion`` and ``playlist_complete`` task bodies, the ingestion
pipeline's canonical timed-caption intake, PostgreSQL + PostgREST (supabase
migrations applied), the evidence registry/outbox and Qdrant.

FIXTURE-BACKED (and nothing else):
  * playlist membership (YouTube playlist scrape),
  * YouTube timed-caption transport (``fetch_timed_youtube_captions``),
  * embedding vectors (a constant unit vector; no model is loaded).
No task body is replaced. Observability is via Celery signals only.
"""

from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLScheduledFixture"
TENANT_ID = "scheduled-playlist-fixture-tenant"
# Second playlist, dispatched directly by the test, with one member whose
# caption track is empty: proves the governed "partial" completion status.
PARTIAL_PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLScheduledPartial"
PARTIAL_OK_ID = "PartialOk01"
PARTIAL_BAD_ID = "PartialBad1"
# Distinct scheduler-path fixture prevents its completion report from being
# confused with the admin-route partial-batch integration case.
SCHEDULED_PARTIAL_PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLScheduledPartial2"
SCHEDULED_PARTIAL_OK_ID = "WeekOk00001"
SCHEDULED_PARTIAL_BAD_ID = "WeekBad0001"
CHILD_REPORT_KEY_ENV = "SCHEDULED_PLAYLIST_REPORT_KEY"
COMPLETE_REPORT_KEY = "scheduled-playlist-fixture:playlist-complete"
VIDEO_URLS = (
    "https://www.youtube.com/watch?v=AbCdEfGh123",
    "https://youtu.be/ZyXwVuTsRQP",
)


def _require_safe_fixture_environment() -> None:
    if os.environ.get("SCHEDULED_PLAYLIST_BROKER_INTEGRATION") != "1":
        raise RuntimeError("fixture worker requires SCHEDULED_PLAYLIST_BROKER_INTEGRATION=1")
    if os.environ.get("IS_PRODUCTION", "").lower() != "false":
        raise RuntimeError("fixture worker requires IS_PRODUCTION=false")
    expected = {
        "CELERY_BROKER_URL": ("redis-test", "5"),
        "REDIS_URL": ("redis-test", "15"),
    }
    for name, (host, database) in expected.items():
        parts = urlsplit(os.environ.get(name, ""))
        if (
            parts.scheme != "redis"
            or parts.hostname != host
            or str(parts.port) != "6379"
            or parts.path != f"/{database}"
            or parts.query
            or parts.username
            or parts.password
        ):
            raise RuntimeError(f"fixture worker refused unexpected {name} destination")
    if os.environ.get("ENABLE_SCHEDULED_YOUTUBE_SYNC", "").lower() != "true":
        raise RuntimeError("fixture worker requires scheduled sync enabled")
    if os.environ.get("CANONICAL_EVIDENCE_TIMED_CAPTION_INTAKE_ENABLED", "").lower() != "true":
        raise RuntimeError("fixture worker requires governed caption intake enabled")
    # Guards against pointing the real intake at anything but the disposable
    # PostgREST gateway / Qdrant / governed collection of this Compose project.
    if os.environ.get("SUPABASE_URL") != "http://scheduled-playlist-gateway:8000":
        raise RuntimeError("fixture worker refused unexpected PostgREST gateway")
    if os.environ.get("QDRANT_URL") != "http://qdrant:6333":
        raise RuntimeError("fixture worker refused unexpected Qdrant endpoint")
    if os.environ.get("CANONICAL_EVIDENCE_COLLECTION") != "governed_evidence_scheduled_playlist":
        raise RuntimeError("fixture worker refused unexpected governed collection")
    if os.environ.get("SCHEDULED_YOUTUBE_SYNC_PLAYLIST_URL") != PLAYLIST_URL:
        raise RuntimeError("fixture worker refused an unexpected playlist")
    if os.environ.get("SCHEDULED_YOUTUBE_SYNC_TENANT_ID") != TENANT_ID:
        raise RuntimeError("fixture worker refused an unexpected tenant")


def _install_synthetic_playlist_hook() -> None:
    """Substitute ONLY the YouTube playlist scrape; the chord stays real."""
    from ingest import youtube_loader

    def synthetic_playlist(url: str) -> list[dict[str, str]]:
        if url == PLAYLIST_URL:
            return [
                # Extra list= parameter proves the governed path strips routing inputs.
                {
                    "url": "https://www.youtube.com/watch?v=AbCdEfGh123&list=InjectedList",
                    "title": "Synthetic A",
                },
                {"url": VIDEO_URLS[1], "title": "Synthetic B"},
            ]
        if url == PARTIAL_PLAYLIST_URL:
            return [
                {"url": f"https://www.youtube.com/watch?v={PARTIAL_OK_ID}", "title": "Partial ok"},
                {
                    "url": f"https://www.youtube.com/watch?v={PARTIAL_BAD_ID}",
                    "title": "Partial bad",
                },
            ]
        if url == SCHEDULED_PARTIAL_PLAYLIST_URL:
            return [
                {
                    "url": f"https://www.youtube.com/watch?v={SCHEDULED_PARTIAL_OK_ID}",
                    "title": "Scheduled partial ok",
                },
                {
                    "url": f"https://www.youtube.com/watch?v={SCHEDULED_PARTIAL_BAD_ID}",
                    "title": "Scheduled partial bad",
                },
            ]
        raise RuntimeError("worker received an unexpected playlist URL")

    # ingest_playlist imports this loader function when the task runs.
    youtube_loader.get_playlist_video_urls = synthetic_playlist


def _install_caption_and_embedding_fixtures() -> None:
    """Substitute the external caption transport and embedding vectors only.

    Everything downstream (cue grouping, release/span registration, rights and
    review gates, outbox, Qdrant projection) is the production code path.
    """
    from app.config import settings
    from ingest import youtube_loader
    from services import embedding_service

    cues_by_video = {
        "AbCdEfGh123": ("Observe without division.", "Attention settles naturally."),
        "ZyXwVuTsRQP": ("Silence precedes insight.", "Insight needs no effort."),
        PARTIAL_OK_ID: ("Rest in the present.", "The present is enough."),
        PARTIAL_BAD_ID: (),  # empty track -> real intake rejects it
        SCHEDULED_PARTIAL_OK_ID: ("A scheduled cue remains reviewable.",),
        SCHEDULED_PARTIAL_BAD_ID: (),  # empty track -> real intake rejects it
    }

    def timed_captions(video_id: str, **_kwargs):
        if video_id not in cues_by_video:
            raise RuntimeError("fixture worker received an unexpected video")
        texts = cues_by_video[video_id]
        return "en", [
            {"start_time_ms": 250 + 1000 * i, "end_time_ms": 900 + 1000 * i, "text": t}
            for i, t in enumerate(texts)
        ]

    youtube_loader.fetch_timed_youtube_captions = timed_captions
    # Why (fixture, production gate untouched): M2's attestation gate rightly refuses
    # YouTube work without a real egress gateway. This journey never touches YouTube
    # (captions/playlist are substituted above), and the worker's entrypoint already
    # pins every endpoint to this Compose project, so only the gate *call* is stubbed
    # here -- same pattern as celery_caption_fixture_worker.py.
    youtube_loader._require_youtube_egress = lambda: None

    class FixtureEmbeddingService:
        def encode_single(self, _text: str) -> list[float]:
            return [1.0] + [0.0] * (settings.embedding_dimension - 1)

    embedding_service.get_embedding_service = FixtureEmbeddingService


def _install_signal_reporters() -> None:
    """Record real task executions to Redis without replacing any task body.

    task_prerun on the per-video task lets the test assert tenant and
    require_governed propagation; task_postrun on playlist_complete exposes the
    real completion status returned by the production callback.
    """
    from celery.signals import task_postrun, task_prerun
    from redis import Redis

    report_redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    if report_redis.ping() is not True:
        raise RuntimeError("fixture report Redis is unavailable")
    child_key = os.environ[CHILD_REPORT_KEY_ENV]

    @task_prerun.connect(weak=False)  # local closures would be GC'd with weak refs
    def _child_started(sender=None, args=None, kwargs=None, **_):
        if sender is not None and sender.name == "tasks.ingest_tasks.orchestrate_ingestion":
            report_redis.rpush(
                child_key, json.dumps({"url": args[0], "kwargs": kwargs}, default=str)
            )

    @task_postrun.connect(weak=False)
    def _playlist_completed(sender=None, retval=None, **_):
        if sender is not None and sender.name == "tasks.ingest_tasks.playlist_complete":
            report_redis.rpush(COMPLETE_REPORT_KEY, json.dumps(retval, default=str))


def main() -> None:
    _require_safe_fixture_environment()
    _install_synthetic_playlist_hook()
    import tasks.ingest_tasks  # noqa: F401 - register the actual tasks in this worker
    from celery_config import celery_app

    _install_caption_and_embedding_fixtures()
    _install_signal_reporters()

    celery_app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--queues=ingestion,ingest_untrusted",
            "--loglevel=info",
            "--hostname=scheduled-playlist-fixture@%h",
        ]
    )


if __name__ == "__main__":
    main()
