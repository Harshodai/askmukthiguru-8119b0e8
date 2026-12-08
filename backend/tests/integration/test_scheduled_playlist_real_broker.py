"""Governed weekly playlist journey over real infrastructure.

REAL: Redis broker, Celery worker/chord and the production task bodies, the
scheduler's weekly claim, canonical timed-caption intake, PostgreSQL +
PostgREST (supabase migrations), evidence registry + sync outbox, Qdrant.
FIXTURE-BACKED: playlist scrape, YouTube caption transport and embedding
vectors (substituted in celery_scheduled_playlist_fixture_worker.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import closing
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models
from redis import Redis

from infrastructure.scheduler import _schedule_slot, sync_youtube_playlist

# Opt-in only: these talk to the disposable scheduled-playlist broker stack (run_scheduled_playlist_broker.sh).
# Without this guard the host full-suite run fails them (2026-12-04).
pytestmark = pytest.mark.skipif(
    not os.environ.get("SCHEDULED_PLAYLIST_BROKER_INTEGRATION"),
    reason="Requires the disposable scheduled-playlist broker stack (run_scheduled_playlist_broker.sh)",
)

PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLScheduledFixture"
PARTIAL_PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLScheduledPartial"
SCHEDULED_PARTIAL_PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLScheduledPartial2"
SCHEDULED_PARTIAL_VIDEO_IDS = ("WeekOk00001", "WeekBad0001")
TENANT_ID = "scheduled-playlist-fixture-tenant"
CORPUS_ID = "scheduled-playlist-fixture"
REPORT_KEY = "scheduled-playlist-fixture:worker-reports"
COMPLETE_KEY = "scheduled-playlist-fixture:playlist-complete"
EXPECTED_VIDEO_URLS = (
    "https://www.youtube.com/watch?v=AbCdEfGh123",
    "https://www.youtube.com/watch?v=ZyXwVuTsRQP",
)
EXPECTED_VIDEO_IDS = ("AbCdEfGh123", "ZyXwVuTsRQP")
POSTGREST_URL = "http://editorial-integration-rest:3000"
QDRANT_URL = "http://qdrant:6333"
COLLECTION = "governed_evidence_scheduled_playlist"


def _assert_disposable_endpoints() -> None:
    """Refuse to run against anything but this Compose project's services."""
    assert os.environ.get("SCHEDULED_PLAYLIST_BROKER_INTEGRATION") == "1"
    assert os.environ.get("IS_PRODUCTION", "").lower() == "false"
    for name, database in (("CELERY_BROKER_URL", "5"), ("REDIS_URL", "15")):
        parts = urlsplit(os.environ.get(name, ""))
        assert parts.scheme == "redis"
        assert parts.hostname == "redis-test"
        assert parts.port == 6379
        assert parts.path == f"/{database}"
        assert not parts.query and not parts.username and not parts.password
    assert os.environ.get("SUPABASE_URL") == "http://scheduled-playlist-gateway:8000"
    assert os.environ.get("QDRANT_URL") == QDRANT_URL
    assert os.environ.get("CANONICAL_EVIDENCE_COLLECTION") == COLLECTION


def _wait_for(predicate, what: str, timeout: float = 45.0):
    """Poll an async side effect (worker, outbox) and fail loudly on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError(f"timed out waiting for {what}")


def _wait_for_worker(celery_app) -> None:
    def ready():
        replies = celery_app.control.inspect(timeout=1).ping() or {}
        return any("scheduled-playlist-fixture@" in name for name in replies)

    _wait_for(ready, "the isolated Celery ingestion worker", 30)


def _releases(db, video_id: str) -> list[dict]:
    return (
        db.table("source_releases")
        .select("id,release_version,status")
        .eq("corpus_id", CORPUS_ID)
        .eq("source_identity", video_id)
        .execute()
        .data
    )


@pytest.mark.asyncio
async def test_governed_scheduler_registers_evidence_projects_and_is_weekly_idempotent():
    _assert_disposable_endpoints()
    from app.config import settings
    from celery_config import celery_app

    assert celery_app.conf.task_always_eager is False
    assert (
        celery_app.conf.task_routes["tasks.ingest_tasks.ingest_playlist"]["queue"]
        == "ingest_untrusted"
    )
    assert settings.enable_scheduled_youtube_sync is True
    assert settings.canonical_evidence_timed_caption_intake_enabled is True
    assert settings.scheduled_youtube_sync_playlist_url == PLAYLIST_URL
    assert settings.scheduled_youtube_sync_tenant_id == TENANT_ID

    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    assert redis.ping() is True
    claim_key = f"scheduler:youtube-sync:slot:{_schedule_slot(datetime.now(UTC))}"
    redis.delete(claim_key, REPORT_KEY, COMPLETE_KEY)

    with (
        SyncPostgrestClient(POSTGREST_URL) as db,
        closing(QdrantClient(url=QDRANT_URL, timeout=5)) as qdrant,
    ):
        assert (
            db.table("source_releases").select("id").eq("corpus_id", CORPUS_ID).execute().data == []
        )
        qdrant.create_collection(
            COLLECTION,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=settings.embedding_dimension, distance=models.Distance.COSINE
                )
            },
        )
        try:
            _wait_for_worker(celery_app)
            await sync_youtube_playlist()

            # 1. Both per-video tasks ran in the real worker with governance kwargs.
            reports = _wait_for(
                lambda: (lambda r: r if len(r) == 2 else None)(redis.lrange(REPORT_KEY, 0, -1)),
                "both child tasks",
                60,
            )
            children = [json.loads(item) for item in reports]
            assert [c["url"] for c in children] == list(EXPECTED_VIDEO_URLS)
            for child in children:
                assert child["kwargs"]["tenant_id"] == TENANT_ID
                assert child["kwargs"]["require_governed"] is True
            assert (
                redis.get(claim_key)
                == f"queued:weekly-youtube-sync-{_schedule_slot(datetime.now(UTC))}"
            )

            # 2. The real playlist_complete callback reports a fully governed batch.
            completions = _wait_for(
                lambda: redis.lrange(COMPLETE_KEY, 0, -1) or None, "playlist completion", 30
            )
            assert len(completions) == 1
            completion = json.loads(completions[0])
            assert completion["status"] == "success"
            assert completion["playlist_url"] == PLAYLIST_URL
            assert (completion["total"], completion["success"], completion["failed"]) == (2, 2, 0)
            assert completion["rejected"] == 0

            # 3. Canonical registry rows exist for both videos, once, under the tenant.
            evidence_by_video: dict[str, dict] = {}
            for video_id in EXPECTED_VIDEO_IDS:
                releases = _releases(db, video_id)
                assert len(releases) == 1 and releases[0]["release_version"] == 1
                rows = (
                    db.table("canonical_evidence")
                    .select("evidence_id,original_text,start_time_ms,end_time_ms,tenant_id")
                    .eq("release_id", releases[0]["id"])
                    .execute()
                    .data
                )
                assert len(rows) == 1 and rows[0]["tenant_id"] == TENANT_ID
                assert rows[0]["start_time_ms"] == 250 and rows[0]["end_time_ms"] == 1900
                evidence_by_video[video_id] = {"release_id": releases[0]["id"], **rows[0]}
            assert evidence_by_video[EXPECTED_VIDEO_IDS[0]]["original_text"] == (
                "Observe without division. Attention settles naturally."
            )

            # 4. Review gates are human-owned; the fixture performs them through
            #    the same RPCs/tables the editorial workflow uses, then the real
            #    outbox consumer projects to Qdrant.
            reviewer = str(uuid4())
            # Why (fixture): the M4 speaker-review trigger refuses a P&K teacher id for a
            # foreign tenant, so this tenant owns its registry row (production check intact).
            db.table("teacher_registry").upsert(
                {
                    "tenant_id": TENANT_ID,
                    "teacher_id": "preethaji",
                    "display_name": "Sri Preethaji",
                    "confirming_review_choice": "sri_preethaji",
                    "aliases": ["preethaji"],
                },
                on_conflict="tenant_id,teacher_id",
            ).execute()
            for item in evidence_by_video.values():
                db.table("evidence_speaker_reviews").insert(
                    {
                        "evidence_id": item["evidence_id"],
                        "teacher_id": "preethaji",
                        "reviewer_id": reviewer,
                        "evidence_ref": "synthetic scheduled-playlist speaker review",
                    }
                ).execute()
                db.rpc(
                    "approve_source_release",
                    {"p_release_id": item["release_id"], "p_approved_by": reviewer},
                ).execute()
                db.table("source_releases").update(
                    {"rights_status": "licensed", "rights_basis_ref": "fixture:approved-rights"}
                ).eq("id", item["release_id"]).execute()
                db.rpc("activate_source_release", {"p_release_id": item["release_id"]}).execute()

            from tasks.evidence_outbox_tasks import drain_evidence_outbox

            drain_evidence_outbox.delay()

            def projected_points():
                points, _ = qdrant.scroll(
                    collection_name=COLLECTION, with_payload=True, with_vectors=False, limit=10
                )
                ready = [p for p in points if p.payload.get("domain_rights_status") == "licensed"]
                return ready if len(ready) == 2 else None

            points = _wait_for(projected_points, "Qdrant projection of both videos", 45)
            by_release = {p.payload["release_id"]: p.payload for p in points}
            for item in evidence_by_video.values():
                payload = by_release[item["release_id"]]
                assert payload["tenant_id"] == TENANT_ID
                assert payload["speaker_verified"] is True
                assert payload["verbatim_text"] == item["original_text"]

            # 5. A second scheduler call in the same week must not re-dispatch:
            #    no extra child task, no extra completion, no extra release.
            await sync_youtube_playlist()
            await asyncio.sleep(1.0)
            assert redis.llen(REPORT_KEY) == 2
            assert redis.llen(COMPLETE_KEY) == 1
            for video_id in EXPECTED_VIDEO_IDS:
                assert len(_releases(db, video_id)) == 1
        finally:
            if COLLECTION in {c.name for c in qdrant.get_collections().collections}:
                qdrant.delete_collection(COLLECTION)
            redis.close()


def test_admin_playlist_with_rejected_member_reports_partial_completion(monkeypatch):
    """One member has an empty caption track.

    The rejected child now returns a structured result instead of raising, so the
    chord completes and ``playlist_complete`` reports ``partial`` (1 ok / 1
    failed). The good member is registered (pending review); the bad one leaves a
    gate rejection and no release.
    """
    _assert_disposable_endpoints()
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import ingest
    from celery_config import celery_app
    from ingest import pipeline

    redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    _wait_for_worker(celery_app)
    app = FastAPI()
    app.state.limiter = ingest.limiter
    app.include_router(ingest.router, prefix="/api")
    app.dependency_overrides[ingest.require_aal2] = lambda: {
        "is_superuser": True,
        "tenant_id": TENANT_ID,
    }
    app.dependency_overrides[ingest.get_container_async] = lambda: SimpleNamespace(
        supabase_client=SyncPostgrestClient(POSTGREST_URL)
    )
    # The disposable internal network cannot resolve YouTube. Caption and playlist
    # transports are already supplied by the worker fixture.
    monkeypatch.setattr(pipeline, "is_url_safe", lambda url: url == PARTIAL_PLAYLIST_URL)
    # Why (fixture): the admin route runs the M2 egress attestation before enqueueing a
    # YouTube URL; this drill has no gateway (transport is fixture-backed in the worker),
    # so stub only that call, as test_caption_batch_real_broker.py does.
    monkeypatch.setattr("ingest.youtube_loader._require_youtube_egress", lambda: None)
    monkeypatch.setattr(ingest.settings, "canonical_evidence_timed_caption_intake_enabled", True)
    with TestClient(app) as http:
        accepted = http.post("/api/ingest", json={"url": PARTIAL_PLAYLIST_URL})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "processing"
    job_id = accepted.json()["job_id"]
    assert job_id
    bad_url = "https://www.youtube.com/watch?v=PartialBad1"
    with SyncPostgrestClient(POSTGREST_URL) as db:
        _wait_for(lambda: _releases(db, "PartialOk01"), "good member registration", 45)
        rejections = _wait_for(
            lambda: (
                db.table("corpus_gate_rejections")
                .select("reason")
                .eq("source_url", bad_url)
                .execute()
                .data
            ),
            "gate rejection of the empty caption track",
            45,
        )
        assert rejections[0]["reason"] == "timed_caption_intake:missing_timed_source_captions"
        assert _releases(db, "PartialBad1") == []

    # Why: completion must now run (it used to be stranded by ChordError) and
    # report the mixed batch as partial, never success.
    # COMPLETE_KEY may also hold the earlier test's report, so select by playlist URL.
    def partial_report():
        for raw in redis.lrange(COMPLETE_KEY, 0, -1):
            report = json.loads(raw)
            if report["playlist_url"] == PARTIAL_PLAYLIST_URL:
                return report
        return None

    completion = _wait_for(partial_report, "partial playlist completion", 45)
    assert completion["playlist_url"] == PARTIAL_PLAYLIST_URL
    assert completion["status"] == "partial"
    assert (completion["success"], completion["failed"]) == (1, 1)
    with TestClient(app) as http:
        status = http.get(f"/api/ingest/status/{job_id}")
    assert status.status_code == 200, status.text
    assert status.json()["status"] == "FAILURE", status.text
    assert status.json()["progress"] == 100
    redis.close()


@pytest.mark.asyncio
async def test_governed_scheduler_dispatches_partial_batch_and_preserves_rejection(monkeypatch):
    """A scheduled playlist with one empty track stays explicitly partial.

    This runs the real scheduler against the disposable Redis broker and worker,
    then checks the real registry and rejection table. Only the source playlist
    and caption transport are fixture-backed by the isolated worker.
    """
    _assert_disposable_endpoints()
    from app.config import settings
    from celery_config import celery_app
    from infrastructure import scheduler

    assert celery_app.conf.task_always_eager is False
    assert settings.enable_scheduled_youtube_sync is True
    assert settings.canonical_evidence_timed_caption_intake_enabled is True
    _wait_for_worker(celery_app)
    monkeypatch.setattr(
        settings, "scheduled_youtube_sync_playlist_url", SCHEDULED_PARTIAL_PLAYLIST_URL
    )
    monkeypatch.setattr(settings, "scheduled_youtube_sync_tenant_id", TENANT_ID)
    # Retain the production weekly-slot implementation while giving this test a
    # unique disposable claim/task id, independent of the success-path test.
    slot = f"{scheduler._schedule_slot()}-partial-{uuid4().hex}"
    monkeypatch.setattr(scheduler, "_schedule_slot", lambda: slot)

    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    claim_key = f"scheduler:youtube-sync:slot:{slot}"
    redis.delete(claim_key)
    try:
        await scheduler.sync_youtube_playlist()
        assert redis.get(claim_key) == f"queued:weekly-youtube-sync-{slot}"

        with SyncPostgrestClient(POSTGREST_URL) as db:

            def completion():
                for raw in redis.lrange(COMPLETE_KEY, 0, -1):
                    report = json.loads(raw)
                    if report["playlist_url"] == SCHEDULED_PARTIAL_PLAYLIST_URL:
                        return report
                return None

            report = _wait_for(completion, "scheduled partial playlist completion", 60)
            assert report["status"] == "partial"
            assert (report["total"], report["success"], report["failed"]) == (2, 1, 1)
            assert report["rejected"] == 1

            def scheduled_child_reports():
                matches = [
                    json.loads(raw)
                    for raw in redis.lrange(REPORT_KEY, 0, -1)
                    if json.loads(raw)["url"].endswith(SCHEDULED_PARTIAL_VIDEO_IDS)
                ]
                return matches if len(matches) == 2 else None

            child_reports = _wait_for(scheduled_child_reports, "both scheduled child tasks", 30)
            assert {item["kwargs"]["tenant_id"] for item in child_reports} == {TENANT_ID}
            assert all(item["kwargs"]["require_governed"] is True for item in child_reports)

            _wait_for(
                lambda: _releases(db, SCHEDULED_PARTIAL_VIDEO_IDS[0]),
                "accepted member registration",
                45,
            )
            rejected_video_url = "https://www.youtube.com/watch?v=" + SCHEDULED_PARTIAL_VIDEO_IDS[1]
            rejection = _wait_for(
                lambda: (
                    db.table("corpus_gate_rejections")
                    .select("reason")
                    .eq("source_url", rejected_video_url)
                    .execute()
                    .data
                ),
                "persisted rejection for the incomplete member",
                45,
            )
            assert rejection[0]["reason"] == "timed_caption_intake:missing_timed_source_captions"
            assert _releases(db, SCHEDULED_PARTIAL_VIDEO_IDS[1]) == []
    finally:
        redis.close()
