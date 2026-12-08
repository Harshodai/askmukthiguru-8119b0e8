"""Real Redis/Celery broker smoke for ordinary timed playlist ingestion."""

from __future__ import annotations

import os
import time
from contextlib import closing
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models
from redis import Redis

from app.api import ingest as ingest_api
from app.config import settings
from services.tenant_context import set_tenant_from_request


@pytest.mark.skipif(
    os.environ.get("CAPTION_BROKER_INTEGRATION") != "1",
    reason="Requires the isolated real Redis/Celery broker Compose project",
)
def test_api_playlist_reaches_real_celery_worker_and_governed_projection(monkeypatch):
    assert os.environ.get("IS_PRODUCTION", "").lower() == "false"
    expected = {
        "CELERY_BROKER_URL": ("redis-test", "6379", "5"),
        "REDIS_URL": ("redis-test", "6379", "15"),
    }
    for name, (host, port, database) in expected.items():
        parts = urlsplit(os.environ.get(name, ""))
        assert (
            parts.scheme == "redis"
            and parts.hostname == host
            and str(parts.port) == port
            and parts.path == f"/{database}"
            and not parts.query
            and not parts.username
            and not parts.password
        ), f"Refusing unexpected {name} destination"
    assert os.environ.get("SUPABASE_URL") == "http://caption-broker-gateway:8000"
    assert os.environ.get("QDRANT_URL") == "http://qdrant:6333"
    assert os.environ.get("CANONICAL_EVIDENCE_COLLECTION") == "governed_evidence_real_broker"

    from celery_config import celery_app

    assert celery_app.conf.task_always_eager is False
    route = celery_app.amqp.router.route(
        {}, "tasks.ingest_tasks.ingest_playlist", args=[], kwargs={}
    )
    assert route["queue"].name == "ingest_untrusted"

    tenant = f"caption-broker-{uuid4().hex}"
    corpus = settings.default_corpus_id
    collection = settings.canonical_evidence_collection
    retry_key = os.environ["CAPTION_FIXTURE_RETRY_KEY"]
    playlist_url = "https://www.youtube.com/playlist?list=PLRealBrokerFixture"

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        Redis.from_url(os.environ["CELERY_BROKER_URL"]) as redis,
    ):
        existing = db.table("source_releases").select("id").eq("corpus_id", corpus).execute().data
        assert existing == []
        redis.delete(retry_key)
        redis.delete("caption-broker-fixture:executions")
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=settings.embedding_dimension,
                    distance=models.Distance.COSINE,
                )
            },
        )

        monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
        monkeypatch.setattr(settings, "canonical_evidence_collection", collection)
        monkeypatch.setattr(settings, "default_corpus_id", corpus)
        # Only the API runs here. The isolated worker supplies synthetic
        # captions and validates the fixture playlist and video identities.
        monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda _url: True)
        monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _url: True)
        monkeypatch.setattr(
            "services.web_search_guardrails.check_url_safety", lambda _url: (True, "")
        )

        app = FastAPI()
        app.include_router(ingest_api.router, prefix="/api")
        app.dependency_overrides[ingest_api.require_aal2] = lambda: {
            "sub": str(uuid4()),
            "tenant_id": tenant,
            "is_superuser": True,
        }
        app.dependency_overrides[ingest_api.get_container_async] = lambda: type(
            "Container", (), {"supabase_client": None}
        )()
        app.dependency_overrides[set_tenant_from_request] = lambda: tenant

        try:
            worker_ready = False
            ready_deadline = time.monotonic() + 20
            while time.monotonic() < ready_deadline:
                replies = celery_app.control.inspect(timeout=1).ping() or {}
                if any("caption-fixture@" in name for name in replies):
                    worker_ready = True
                    break
                time.sleep(0.25)
            assert worker_ready, "isolated Celery ingestion worker did not become ready"
            queues = celery_app.control.inspect(timeout=1).active_queues() or {}
            isolated = [q for name, q in queues.items() if "caption-fixture@" in name]
            general = [q for name, q in queues.items() if "caption-general@" in name]
            assert len(isolated) == len(general) == 1
            assert {q["name"] for q in isolated[0]} == {"ingest_untrusted"}
            assert {q["name"] for q in general[0]} == {"ingestion"}

            # A separately routed worker has a reachable direct-egress canary. It must
            # reject the real task at its boundary and must not retry or fetch captions.
            from tasks.ingest_tasks import orchestrate_ingestion

            leak = orchestrate_ingestion.apply_async(
                args=("https://www.youtube.com/watch?v=RealBroker1",), queue="caption_leak_test"
            )
            leak_result = leak.get(timeout=30)
            assert leak_result["classification"] == "source_egress_unavailable"
            assert int(redis.get(retry_key) or 0) == 0
            assert redis.lrange("caption-broker-fixture:executions", 0, -1) == [
                f"tasks.ingest_tasks.orchestrate_ingestion:{leak.id}".encode()
            ]
            redis.delete("caption-broker-fixture:executions")

            with TestClient(app) as client:
                response = client.post(
                    "/api/ingest",
                    json={"url": playlist_url, "tags": ["attention"], "max_accuracy": False},
                )
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "processing"

            deadline = time.monotonic() + 45
            releases = []
            while time.monotonic() < deadline:
                attempts = int(redis.get(retry_key) or 0)
                releases = (
                    db.table("source_releases")
                    .select("id,release_version")
                    .eq("corpus_id", corpus)
                    .eq("source_identity", "RealBroker1")
                    .execute()
                    .data
                )
                if attempts >= 2 and releases:
                    break
                time.sleep(0.25)
            assert int(redis.get(retry_key) or 0) >= 2, "Celery task did not retry via Redis broker"
            assert len(releases) == 1 and releases[0]["release_version"] == 1

            # The transient caption error must retry the same task, never publish a second child.
            executions = [
                v.decode() for v in redis.lrange("caption-broker-fixture:executions", 0, -1)
            ]
            playlists = [v for v in executions if ".ingest_playlist:" in v]
            videos = [v for v in executions if ".orchestrate_ingestion:" in v]
            assert len(playlists) == 1 and len(videos) == 2 and videos[0] == videos[1]

            release_id = releases[0]["id"]
            evidence_rows = (
                db.table("canonical_evidence")
                .select("evidence_id,original_text,start_time_ms,end_time_ms,provenance")
                .eq("release_id", release_id)
                .execute()
                .data
            )
            assert len(evidence_rows) == 1
            evidence = evidence_rows[0]
            assert evidence["original_text"] == (
                "Observe without division. Attention settles naturally."
            )
            assert evidence["start_time_ms"] == 250 and evidence["end_time_ms"] == 1900
            assert evidence["provenance"]["caption_cues"] == [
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
            ]

            reviewer = str(uuid4())
            db.table("evidence_speaker_reviews").insert(
                {
                    "evidence_id": evidence["evidence_id"],
                    "teacher_id": "caption-fixture-teacher",
                    "reviewer_id": reviewer,
                    "evidence_ref": "synthetic real-broker speaker review",
                }
            ).execute()
            db.rpc(
                "approve_source_release", {"p_release_id": release_id, "p_approved_by": reviewer}
            ).execute()
            db.table("source_releases").update(
                {"rights_status": "licensed", "rights_basis_ref": "fixture:approved-rights"}
            ).eq("id", release_id).execute()
            db.rpc("activate_source_release", {"p_release_id": release_id}).execute()

            # The outbox task uses the same real broker and separately running worker.
            from tasks.evidence_outbox_tasks import drain_evidence_outbox

            drain_evidence_outbox.delay()
            deadline = time.monotonic() + 30
            projected = []
            while time.monotonic() < deadline:
                projected, _ = qdrant.scroll(
                    collection_name=collection,
                    scroll_filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="release_id", match=models.MatchValue(value=release_id)
                            )
                        ]
                    ),
                    with_payload=True,
                    with_vectors=False,
                )
                if projected and projected[0].payload.get("domain_rights_status") == "licensed":
                    break
                time.sleep(0.25)
            assert len(projected) == 1
            assert projected[0].payload["tenant_id"] == tenant
            assert projected[0].payload["speaker_verified"] is True
            assert projected[0].payload["verbatim_text"] == evidence["original_text"]
            inspector = celery_app.control.inspect(timeout=1)
            for snapshot in (inspector.active() or {}, inspector.reserved() or {}):
                assert any("caption-fixture@" in name for name in snapshot), snapshot
                assert not any(
                    task.get("id") == videos[0].rsplit(":", 1)[1]
                    for tasks in snapshot.values()
                    for task in tasks
                )
        finally:
            if collection in {item.name for item in qdrant.get_collections().collections}:
                qdrant.delete_collection(collection)
