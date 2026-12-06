"""Runs the REAL bulk CLI (scripts/ingestion/bulk_ingest_video.py as __main__) on the disposable stack.

REAL: the CLI's argparse + tenant resolution + asyncio loop + IngestionPipeline.ingest_url,
the canonical timed-caption intake, PostgreSQL/PostgREST registry (migrations applied).
FIXTURE-BACKED (same two seams as celery_scheduled_playlist_fixture_worker.py, nothing else):
YouTube caption transport + embedding vectors. The YouTube egress-gate CALL is stubbed because
this journey never touches YouTube (captions are substituted) and the endpoint guard below
pins every destination to this Compose project; the production gate itself is untouched.

Usage (inside the scheduled-playlist-tests container): python -m tests.integration.bulk_cli_fixture_runner <cli args>
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

CLI = Path(__file__).resolve().parents[2] / "scripts" / "ingestion" / "bulk_ingest_video.py"
CUES = {
    "BulkCliA001": ("Tenant alpha cue one.", "Tenant alpha cue two."),
    "BulkCliB001": ("Tenant beta cue one.",),
    "BulkCliN001": ("This must never be ingested.",),
    # Empty caption tracks: the real intake rejects them, so the source FAILS (negative cases).
    "BulkCliF001": (),
    "BulkCliF002": (),
    "BulkCliM001": ("Mixed run: this one succeeds.",),
}


def _guard() -> None:
    # Same refusal posture as the fixture worker: only this Compose project's services.
    if os.environ.get("IS_PRODUCTION", "").lower() != "false":
        raise RuntimeError("bulk CLI runner requires IS_PRODUCTION=false")
    if os.environ.get("SUPABASE_URL") != "http://scheduled-playlist-gateway:8000":
        raise RuntimeError("bulk CLI runner refused unexpected PostgREST gateway")
    if os.environ.get("QDRANT_URL") != "http://qdrant:6333":
        raise RuntimeError("bulk CLI runner refused unexpected Qdrant endpoint")
    if "redis-test" not in os.environ.get("REDIS_URL", ""):
        raise RuntimeError("bulk CLI runner refused unexpected Redis")


def _install_fixtures() -> None:
    from app.config import settings
    from ingest import youtube_loader
    from services import embedding_service

    def timed_captions(video_id: str, **_kw):
        if video_id not in CUES:
            raise RuntimeError("bulk CLI runner received an unexpected video")
        return "en", [
            {"start_time_ms": 250 + 1000 * i, "end_time_ms": 900 + 1000 * i, "text": t}
            for i, t in enumerate(CUES[video_id])
        ]

    youtube_loader.fetch_timed_youtube_captions = timed_captions
    youtube_loader._require_youtube_egress = lambda: None

    class FixtureEmbeddingService:
        def encode_single(self, _text: str) -> list[float]:
            return [1.0] + [0.0] * (settings.embedding_dimension - 1)

    # The CLI does `from services.embedding_service import EmbeddingService`, so patch the source.
    embedding_service.EmbeddingService = FixtureEmbeddingService
    embedding_service.get_embedding_service = FixtureEmbeddingService


if __name__ == "__main__":
    _guard()
    sys.path.insert(0, str(CLI.parents[2]))
    _install_fixtures()
    sys.argv = [str(CLI), *sys.argv[1:]]
    runpy.run_path(str(CLI), run_name="__main__")
