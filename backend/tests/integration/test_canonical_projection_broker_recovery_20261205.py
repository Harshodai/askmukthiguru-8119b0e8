"""Durable canonical outbox recovery through a real disposable Celery broker.

The runner keeps synthetic PostgreSQL/PostgREST, Redis, Qdrant and Memgraph data
in a unique Compose project. It registers a reviewed synthetic v1, queues the
projection task while no worker is running, then starts a fresh worker and
checks projection, idempotency, correction and withdrawal across all stores.
No hosted endpoint or real teacher/source approval is used.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from urllib.parse import urlsplit

import pytest
from celery.result import AsyncResult
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models
from redis import Redis

from app.config import settings
from services.evidence_adapters.memgraph_projection import PROJECTION_CONSTRAINT

PROJECT = os.getenv("CANONICAL_PROJECTION_BROKER_PROJECT", "")
QUEUE = "web-projection-fixture"
TENANT = "canonical-projection-broker-fixture"
CORPUS = "canonical-projection-broker-fixture"
SOURCE_IDENTITY = "canonical-projection-broker-source"
SOURCE_URL = "https://example.invalid/canonical-projection-broker-fixture"
COLLECTION = "governed_evidence_web_ingest_projection"
REVIEWER = "00000000-0000-4000-8000-000000000091"
TASK_KEY = "canonical-projection-broker:task-id"
VECTOR = [1.0] + [0.0] * 1023


def _inside_disposable_project() -> bool:
    if not PROJECT.startswith("amg-canonical-projection-broker-"):
        return False
    return (
        settings.is_production is False
        and settings.supabase_url == "http://web-ingest-gateway:8000"
        and settings.qdrant_url == "http://qdrant:6333"
        and settings.memgraph_uri == "bolt://memgraph:7687"
        and urlsplit(settings.redis_url).hostname == "redis-test"
        and urlsplit(settings.redis_url).path == "/15"
        and urlsplit(os.getenv("CELERY_BROKER_URL", "")).hostname == "redis-test"
        and urlsplit(os.getenv("CELERY_BROKER_URL", "")).path == "/5"
    )


pytestmark = pytest.mark.skipif(
    not _inside_disposable_project(),
    reason="Run only through the unique canonical projection broker Compose harness",
)


def _clients():
    return (
        SyncPostgrestClient("http://editorial-integration-rest:3000"),
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)),
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5),
        Redis.from_url(os.environ["CELERY_BROKER_URL"], decode_responses=True),
    )


def _register_reviewed_v1(db, text: str, concept: str) -> tuple[str, dict]:
    release_id = (
        db.rpc(
            "register_evidence_document",
            {
                "p_corpus_id": CORPUS,
                "p_tenant_id": TENANT,
                "p_source_url": SOURCE_URL,
                "p_source_identity": SOURCE_IDENTITY,
                "p_source_id": SOURCE_IDENTITY,
                "p_title": "Synthetic canonical broker recovery",
                "p_text": text,
                "p_ranges": [[0, len(text)]],
                "p_tags": ["canonical-broker-recovery"],
            },
        )
        .execute()
        .data
    )
    [row] = (
        db.table("canonical_evidence")
        .select("evidence_id,release_id,source_version,original_text,content_hash,provenance")
        .eq("release_id", release_id)
        .execute()
        .data
    )
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture only"}
    ).eq("id", release_id).execute()
    db.rpc(
        "approve_source_release", {"p_release_id": release_id, "p_approved_by": REVIEWER}
    ).execute()
    db.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": row["evidence_id"],
            "teacher_id": "fixture-teacher",
            "reviewer_id": REVIEWER,
            "evidence_ref": "synthetic fixture attribution",
        }
    ).execute()
    db.table("evidence_graph_reviews").insert(
        {
            "evidence_id": row["evidence_id"],
            "tenant_id": TENANT,
            "concept_id": concept,
            "concept_name": concept.title(),
            "reviewer_id": REVIEWER,
            "review_ref": "synthetic fixture graph review",
            "review_status": "approved",
        }
    ).execute()
    db.table("evidence_okf_reviews").insert(
        {
            "evidence_id": row["evidence_id"],
            "tenant_id": TENANT,
            "title": concept.title(),
            "body": "Synthetic reviewed OKF note.",
            "concepts": [concept],
            "reviewer_id": REVIEWER,
            "review_ref": "synthetic fixture OKF review",
            "review_status": "approved",
        }
    ).execute()
    db.rpc("activate_source_release", {"p_release_id": release_id}).execute()
    return release_id, row


def _enqueue_and_wait(redis: Redis, *, timeout: int = 60) -> dict[str, int]:
    from tasks.evidence_outbox_tasks import drain_evidence_outbox

    result = drain_evidence_outbox.apply_async(queue=QUEUE)
    redis.set(TASK_KEY, result.id, ex=300)
    result.get(timeout=timeout, propagate=True)
    return result.result


def _await_queued_task(redis: Redis) -> dict[str, int]:
    from celery_config import celery_app

    task_id = redis.get(TASK_KEY)
    assert task_id, "phase two did not persist the queued Celery task id"
    result = AsyncResult(task_id, app=celery_app)
    result.get(timeout=60, propagate=True)
    return result.result


def _projection_state(db, qdrant, graph) -> tuple[dict, dict, dict]:
    points, _ = qdrant.scroll(COLLECTION, with_payload=True, with_vectors=True, limit=100)
    vector_rows = {
        point.payload["evidence_id"]: point
        for point in points
        if point.payload.get("domain_rights_status") == "licensed" and point.vector
    }
    with graph.session() as session:
        graph_rows = {
            row["evidence_id"]: row
            for row in session.run(
                "MATCH (n:GovernedEvidenceProjection:TUTeachingUnit) "
                "WHERE n.tenant_id=$tenant AND n.release_status='active' "
                "RETURN n.evidence_id AS evidence_id, "
                "n.release_id AS release_id,n.source_version AS source_version, "
                "n.source_hash AS source_hash,n.release_status AS release_status",
                tenant=TENANT,
            )
        }
    okf_rows = {
        row["evidence_id"]: row
        for row in db.table("evidence_okf_projection")
        .select("evidence_id,revision_id")
        .execute()
        .data
    }
    return vector_rows, graph_rows, okf_rows


def _assert_active_version(db, qdrant, graph, *, evidence_id, release_id, version, checksum):
    vector_rows, graph_rows, okf_rows = _projection_state(db, qdrant, graph)
    assert set(vector_rows) == set(graph_rows) == set(okf_rows) == {evidence_id}
    vector = vector_rows[evidence_id]
    assert vector.payload["domain_rights_status"] == "licensed"
    assert vector.payload["release_id"] == release_id
    assert vector.payload["source_release_version"] == str(version)
    assert vector.payload["source_release_checksum"] == checksum
    assert vector.vector is not None
    graph_row = graph_rows[evidence_id]
    assert graph_row["release_id"] == release_id
    assert graph_row["source_version"] == str(version)
    assert graph_row["source_hash"] == checksum
    assert graph_row["release_status"] == "active"
    okf = (
        db.rpc(
            "search_evidence_okf_projection",
            {
                "p_tenant_id": TENANT,
                "p_corpus_id": CORPUS,
                "p_vector": VECTOR,
                "p_limit": 10,
                "p_floor": 0.99,
                "p_teacher_id": None,
            },
        )
        .execute()
        .data
    )
    assert [row["evidence_id"] for row in okf] == [evidence_id]
    assert okf[0]["source_version"] == str(version)
    assert okf[0]["source_hash"] == checksum


def _assert_release_outbox_drained(db, release_id: str) -> None:
    rows = (
        db.table("corpus_sync_outbox")
        .select("target_store,status")
        .eq("release_id", release_id)
        .execute()
        .data
    )
    assert rows
    assert {row["target_store"] for row in rows} == {"qdrant", "memgraph", "okf"}
    assert all(row["status"] == "completed" for row in rows), rows


def test_phase_one_commits_reviewed_source_with_pending_outbox():
    db, qdrant_context, graph, redis = _clients()
    try:
        qdrant = qdrant_context.__enter__()
        assert not db.table("source_releases").select("id").eq("corpus_id", CORPUS).execute().data
        qdrant.create_collection(
            COLLECTION,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=len(VECTOR), distance=models.Distance.COSINE
                )
            },
        )
        with graph.session() as session:
            session.run(PROJECTION_CONSTRAINT).consume()
        release_id, row = _register_reviewed_v1(
            db, "Synthetic version one is kept until a fresh worker resumes it.", "stillness"
        )
        assert row["source_version"] == "1"
        outbox = (
            db.table("corpus_sync_outbox")
            .select("target_store,evidence_id,status")
            .eq("release_id", release_id)
            .execute()
            .data
        )
        assert {item["target_store"] for item in outbox} == {"qdrant", "memgraph", "okf"}
        assert {item["evidence_id"] for item in outbox} == {row["evidence_id"]}
        assert all(item["status"] == "pending" for item in outbox)
        assert qdrant.count(COLLECTION, exact=True).count == 0
        with graph.session() as session:
            assert (
                session.run(
                    "MATCH (n:GovernedEvidenceProjection {evidence_id: $id}) RETURN count(n) AS n",
                    id=row["evidence_id"],
                ).single()["n"]
                == 0
            )
        assert not db.table("evidence_okf_projection").select("evidence_id").execute().data
        redis.delete(TASK_KEY)
    finally:
        graph.close()
        qdrant_context.__exit__(None, None, None)
        redis.close()
        db.session.close()


def test_phase_two_queues_before_worker_restart():
    db, qdrant_context, graph, redis = _clients()
    try:
        qdrant = qdrant_context.__enter__()
        assert qdrant.count(COLLECTION, exact=True).count == 0
        assert db.table("corpus_sync_outbox").select("id").eq("status", "pending").execute().data
        from tasks.evidence_outbox_tasks import drain_evidence_outbox

        result = drain_evidence_outbox.apply_async(queue=QUEUE)
        redis.set(TASK_KEY, result.id, ex=300)
        assert result.state == "PENDING"
    finally:
        graph.close()
        qdrant_context.__exit__(None, None, None)
        redis.close()
        db.session.close()


def test_phase_three_worker_restart_projects_and_replays_correction_withdrawal():
    db, qdrant_context, graph, redis = _clients()
    try:
        qdrant = qdrant_context.__enter__()
        initial_counts = _await_queued_task(redis)
        assert set(initial_counts) == {"qdrant", "memgraph", "okf"}
        assert all(count > 0 for count in initial_counts.values()), initial_counts
        [v1] = (
            db.table("canonical_evidence")
            .select("evidence_id,release_id,source_version,original_text,content_hash,provenance")
            .eq("source_id", SOURCE_IDENTITY)
            .eq("source_version", "1")
            .execute()
            .data
        )
        [release1] = (
            db.table("source_releases")
            .select("id,release_version,content_checksum")
            .eq("id", v1["release_id"])
            .execute()
            .data
        )
        first_text = "Synthetic version one is kept until a fresh worker resumes it."
        assert release1["content_checksum"] == hashlib.sha256(first_text.encode()).hexdigest()
        _assert_release_outbox_drained(db, release1["id"])
        _assert_active_version(
            db,
            qdrant,
            graph,
            evidence_id=v1["evidence_id"],
            release_id=release1["id"],
            version=1,
            checksum=release1["content_checksum"],
        )

        # A duplicate broker task sees no pending rows and cannot create extra points.
        assert _enqueue_and_wait(redis) == {"qdrant": 0, "memgraph": 0, "okf": 0}
        assert set(_projection_state(db, qdrant, graph)[0]) == {v1["evidence_id"]}

        release2, v2 = _register_reviewed_v1(
            db, "Synthetic version two corrects the teaching and source coordinates.", "attention"
        )
        second_text = v2["original_text"]
        [source2] = (
            db.table("source_releases")
            .select("release_version,content_checksum")
            .eq("id", release2)
            .execute()
            .data
        )
        assert source2["release_version"] == 2
        assert source2["content_checksum"] == hashlib.sha256(second_text.encode()).hexdigest()
        correction_counts = _enqueue_and_wait(redis)
        assert all(count > 0 for count in correction_counts.values()), correction_counts
        _assert_release_outbox_drained(db, release2)
        original = (
            db.table("canonical_evidence")
            .select("evidence_id,release_id,source_version,original_text")
            .eq("evidence_id", v1["evidence_id"])
            .single()
            .execute()
            .data
        )
        assert original["original_text"] == first_text and original["source_version"] == "1"
        assert original["release_id"] == release1["id"]
        _assert_active_version(
            db,
            qdrant,
            graph,
            evidence_id=v2["evidence_id"],
            release_id=release2,
            version=2,
            checksum=source2["content_checksum"],
        )
        assert v1["evidence_id"] not in _projection_state(db, qdrant, graph)[0]

        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": release2, "p_reason": "synthetic broker replay withdrawal"},
        ).execute()
        withdrawal_counts = _enqueue_and_wait(redis)
        assert all(count > 0 for count in withdrawal_counts.values()), withdrawal_counts
        _assert_release_outbox_drained(db, release2)
        vector_rows, graph_rows, okf_rows = _projection_state(db, qdrant, graph)
        assert not vector_rows and not graph_rows and not okf_rows
        points, _ = qdrant.scroll(COLLECTION, with_payload=True, with_vectors=True, limit=100)
        assert {point.payload["evidence_id"] for point in points} == {
            v1["evidence_id"],
            v2["evidence_id"],
        }
        assert all(point.payload["domain_rights_status"] == "unverified" for point in points)
        assert all(point.vector is None or not point.vector for point in points)
    finally:
        graph.close()
        qdrant_context.__exit__(None, None, None)
        redis.close()
        db.session.close()
