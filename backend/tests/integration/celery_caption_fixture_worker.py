"""Run a real Celery worker with synthetic timed-caption transport only."""

from __future__ import annotations

import os
from urllib.parse import urlsplit


def _validate_fixture_runtime() -> None:
    if os.environ.get("CAPTION_BROKER_INTEGRATION") != "1":
        raise RuntimeError("fixture worker requires CAPTION_BROKER_INTEGRATION=1")
    if os.environ.get("IS_PRODUCTION", "").lower() != "false":
        raise RuntimeError("fixture worker requires IS_PRODUCTION=false")
    expected = {
        "CELERY_BROKER_URL": ("redis-test", "6379", "5"),
        "REDIS_URL": ("redis-test", "6379", "15"),
    }
    for name, (host, port, database) in expected.items():
        value = os.environ.get(name, "")
        parts = urlsplit(value)
        if (
            parts.scheme != "redis"
            or parts.hostname != host
            or str(parts.port) != port
            or parts.path != f"/{database}"
            or parts.query
            or parts.username
            or parts.password
        ):
            raise RuntimeError(f"fixture worker refused unexpected {name} destination")
    if os.environ.get("SUPABASE_URL") != "http://caption-broker-gateway:8000":
        raise RuntimeError("fixture worker refused unexpected PostgREST gateway")
    if os.environ.get("QDRANT_URL") != "http://qdrant:6333":
        raise RuntimeError("fixture worker refused unexpected Qdrant endpoint")
    if os.environ.get("CANONICAL_EVIDENCE_COLLECTION") != "governed_evidence_real_broker":
        raise RuntimeError("fixture worker refused unexpected governed collection")


def _install_caption_fixtures() -> None:
    from redis import Redis

    from app.config import settings
    from ingest import pipeline, youtube_loader
    from services import embedding_service

    fixture_video_id = "RealBroker1"
    fixture_playlist_url = "https://www.youtube.com/playlist?list=PLRealBrokerFixture"
    fixture_video_url = f"https://www.youtube.com/watch?v={fixture_video_id}"
    retry_key = os.environ["CAPTION_FIXTURE_RETRY_KEY"]
    counter = Redis.from_url(os.environ["CELERY_BROKER_URL"])
    counter.delete(retry_key)

    def playlist_videos(url: str) -> list[dict[str, str]]:
        if url != fixture_playlist_url:
            raise RuntimeError("real-broker fixture worker received an unexpected playlist")
        return [{"url": fixture_video_url, "title": "Synthetic real-broker caption"}]

    def timed_captions(video_id: str, **_kwargs):
        if video_id != fixture_video_id:
            raise RuntimeError("real-broker fixture worker received an unexpected video")
        attempt = counter.incr(retry_key)
        if attempt == 1:
            raise TimeoutError("synthetic first-attempt caption transport failure")
        return (
            "en",
            [
                {
                    "start_time_ms": 250,
                    "end_time_ms": 900,
                    "text": "Observe without division.",
                },
                {
                    "start_time_ms": 1200,
                    "end_time_ms": 1900,
                    "text": "Attention settles naturally.",
                },
            ],
        )

    youtube_loader.get_playlist_video_urls = playlist_videos
    pipeline.get_playlist_video_urls = playlist_videos
    youtube_loader.fetch_timed_youtube_captions = timed_captions
    # The worker's internal Compose network and validated endpoints isolate
    # the synthetic transport above from external services.
    youtube_loader._require_youtube_egress = lambda: None

    class FixtureEmbeddingService:
        def encode_single(self, _text: str) -> list[float]:
            return [1.0] + [0.0] * (settings.embedding_dimension - 1)

    embedding_service.get_embedding_service = FixtureEmbeddingService


def main() -> None:
    _validate_fixture_runtime()
    _install_caption_fixtures()
    from celery_config import celery_app

    celery_app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--queues=ingestion",
            "--loglevel=info",
            "--hostname=caption-fixture@%h",
        ]
    )


if __name__ == "__main__":
    main()
