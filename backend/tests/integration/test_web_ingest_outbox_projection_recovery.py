"""Normal URL intake through the real outbox worker, projection and recovery.

REAL: admin /ingest-url route, Redis/Celery broker, URL worker task, Postgres/PostgREST
governance RPCs and outbox rows, the real drain_evidence_outbox task, Qdrant, Memgraph and
the OKF projection (including a genuine Qdrant stop/start outage).
FIXTURE: the fetched web page (synthetic v1/v2 text served by celery_web_ingest_fixture_worker),
the embedding vector (constant, in celery_web_ingest_projection_worker), the reviewer identity
and the disposable tmpfs databases. No live website, provider or production store is touched.
"""

from __future__ import annotations

import os
import time
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models
from redis import Redis

from app.api import admin
from app.config import settings
from celery_config import celery_app
from services.evidence_adapters.memgraph_adapter import MemgraphEvidenceAdapter
from services.evidence_adapters.memgraph_projection import PROJECTION_CONSTRAINT
from services.evidence_adapters.okf_projection import GovernedOKFEvidenceAdapter
from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from tasks.evidence_outbox_tasks import drain_evidence_outbox

# Opt-in only: these talk to the disposable web projection stack (run_web_ingest_projection_recovery.sh).
# Without this guard the host full-suite run fails them (2026-12-04).
pytestmark = pytest.mark.skipif(
    not os.environ.get("WEB_INGEST_FIXTURE_VERSION_KEY"),
    reason="Requires the disposable web projection stack (run_web_ingest_projection_recovery.sh)",
)

URL = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
TENANT = "web-ingest-projection-fixture"
CORPUS = "web-ingest-projection-fixture"
COLLECTION = "governed_evidence_web_ingest_projection"
BROKER_QUEUE = "web-projection-fixture"


def _assert_isolated_fixture() -> None:
    assert os.environ.get("WEB_INGEST_PROJECTION_FIXTURE") == "1"
    assert os.environ.get("IS_PRODUCTION", "").lower() == "false"
    assert os.environ.get("SUPABASE_URL") == "http://web-ingest-gateway:8000"
    assert os.environ.get("QDRANT_URL") == "http://qdrant:6333"
    assert os.environ.get("MEMGRAPH_URI") == "bolt://memgraph:7687"
    parsed = urlsplit(os.environ.get("CELERY_BROKER_URL", ""))
    assert (
        parsed.scheme == "redis"
        and parsed.hostname == "redis-test"
        and parsed.port == 6379
        and parsed.path == "/5"
        and not parsed.username
        and not parsed.password
        and not parsed.query
    )
    assert settings.canonical_evidence_collection == COLLECTION
    assert settings.canonical_evidence_memgraph_projection_enabled is True
    assert settings.canonical_evidence_okf_projection_enabled is True


def _clients():
    return (
        SyncPostgrestClient("http://editorial-integration-rest:3000"),
        QdrantClient(url="http://qdrant:6333", timeout=4),
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=3),
        Redis.from_url(os.environ["CELERY_BROKER_URL"], decode_responses=True),
    )


def _create_collection(qdrant) -> None:
    qdrant.create_collection(
        COLLECTION,
        vectors_config={
            "passage_dense": models.VectorParams(
                size=settings.embedding_dimension, distance=models.Distance.COSINE
            )
        },
    )


def _ready_worker() -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        replies = celery_app.control.inspect(timeout=1).ping() or {}
        if any("web-projection-fixture@" in name for name in replies):
            return
        time.sleep(0.2)
    pytest.fail("real canonical outbox Celery worker did not become ready")


def _dispatch(*, repeat_until_empty: bool = False) -> dict[str, int]:
    _ready_worker()
    final: dict[str, int] = {}
    for _ in range(12 if repeat_until_empty else 1):
        result = drain_evidence_outbox.apply_async(queue=BROKER_QUEUE)
        final = result.get(timeout=45, propagate=True)
        if not repeat_until_empty or not any(final.values()):
            return final
    pytest.fail(f"canonical projection queue did not drain: {final}")


def _db_rows(db, table: str, release_id: str) -> list[dict]:
    return db.table(table).select("*").eq("release_id", release_id).execute().data


def _ids(db, collection, graph, *, tenant=TENANT) -> tuple[str, str, str]:
    releases = (
        db.table("source_releases")
        .select("id,release_version,status,rights_status")
        .eq("corpus_id", CORPUS)
        .eq("source_url", URL)
        .order("release_version")
        .execute()
        .data
    )
    if not releases:
        raise AssertionError("normal URL worker has not registered a source release")
    release = releases[-1]
    evidence = (
        db.table("canonical_evidence")
        .select("evidence_id,source_id,original_text")
        .eq("release_id", release["id"])
        .execute()
        .data
    )
    if len(evidence) != 1:
        raise AssertionError("expected exactly one synthetic canonical evidence span")
    return release["id"], evidence[0]["evidence_id"], evidence[0]["source_id"]


def _register_url_and_wait(*, actor: str) -> dict:
    app = FastAPI()
    app.include_router(admin.admin_router, prefix="/api/admin")
    app.dependency_overrides[admin._require_admin] = lambda: {
        "sub": actor,
        "tenant_id": TENANT,
        "is_superuser": True,
    }
    # Fixture worker returns synthetic text; bypassing the API gate is not egress evidence.
    with patch("ingestion.web_ingest_pipeline._require_isolated_egress"), TestClient(app) as client:
        response = client.post("/api/admin/ingest-url", json={"url": URL, "mode": "static"})
    assert response.status_code == 200, response.text
    queued = response.json()
    assert queued.get("status") == "queued" and queued.get("task_id")
    result = celery_app.AsyncResult(queued["task_id"])
    try:
        payload = result.get(timeout=60, propagate=True)
    except Exception as exc:
        raise AssertionError(f"normal URL ingestion failed: {result.info!r}") from exc
    assert payload.get("status") == "ok", payload
    assert payload.get("publication_state") == "pending_review"
    return payload


def _approve_and_review(db, release_id: str, evidence_id: str, reviewer_id: str) -> None:
    db.rpc(
        "approve_source_release", {"p_release_id": release_id, "p_approved_by": reviewer_id}
    ).execute()
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture only"}
    ).eq("id", release_id).execute()
    db.rpc("activate_source_release", {"p_release_id": release_id}).execute()
    db.table("evidence_graph_reviews").insert(
        {
            "evidence_id": evidence_id,
            "tenant_id": TENANT,
            "reviewer_id": reviewer_id,
            "review_ref": "synthetic fixture graph review",
            "concept_id": "reflection",
            "concept_name": "Reflection",
            "review_status": "approved",
        }
    ).execute()
    db.table("evidence_okf_reviews").insert(
        {
            "evidence_id": evidence_id,
            "tenant_id": TENANT,
            "reviewer_id": reviewer_id,
            "review_ref": "synthetic fixture OKF review",
            "title": "Reflection",
            "body": "Synthetic fixture note for projection only.",
            "concepts": ["reflection"],
            "review_status": "approved",
        }
    ).execute()


def _assert_all_stores(candidate_id: str, qdrant, graph, db, *, expected: bool) -> None:
    vector = QdrantEvidenceAdapter(qdrant, COLLECTION, tenant_id=TENANT, corpus_id=CORPUS)
    concepts = MemgraphEvidenceAdapter(graph, tenant_id=TENANT)
    okf = GovernedOKFEvidenceAdapter(db, tenant_id=TENANT, corpus_id=CORPUS)
    vector_ids = {item.evidence_id for item in vector.search(query_dense=[1.0] + [0.0] * 1023)}
    graph_ids = {item.evidence_id for item in concepts.discover_by_concepts(["Reflection"])}
    okf_ids = {
        item.evidence_id
        for item in okf.search(query_dense=[1.0] + [0.0] * 1023, raise_on_error=True)
    }
    for found in (vector_ids, graph_ids, okf_ids):
        assert (candidate_id in found) is expected, found
        assert len(found) == (1 if expected else 0), found


def test_setup_normal_url_registration_and_review_without_projection():
    _assert_isolated_fixture()
    db, qdrant, graph, redis = _clients()
    try:
        assert not db.table("source_releases").select("id").eq("corpus_id", CORPUS).execute().data
        collections = {item.name for item in qdrant.get_collections().collections}
        if COLLECTION in collections:
            qdrant.delete_collection(COLLECTION)
        _create_collection(qdrant)
        with graph.session() as session:
            session.run(PROJECTION_CONSTRAINT).consume()

        version_key = os.environ["WEB_INGEST_FIXTURE_VERSION_KEY"]
        fail_next_key = os.environ["WEB_INGEST_FIXTURE_FAIL_NEXT_KEY"]
        attempt_key = os.environ["WEB_INGEST_FIXTURE_ATTEMPT_KEY"]
        redis.delete(version_key, fail_next_key, attempt_key)
        redis.set(version_key, "v1")
        redis.set(fail_next_key, "1")
        result = _register_url_and_wait(actor=str(uuid4()))
        assert result["spans_registered"] == 1
        assert int(redis.get(attempt_key) or 0) >= 2

        [release] = (
            db.table("source_releases")
            .select("id,rights_status,status")
            .eq("corpus_id", CORPUS)
            .eq("source_url", URL)
            .execute()
            .data
        )
        [evidence] = (
            db.table("canonical_evidence")
            .select("evidence_id,original_text")
            .eq("release_id", release["id"])
            .execute()
            .data
        )
        assert evidence["original_text"] == (
            "Observe the mind without division. Quiet attention brings clarity."
        )
        assert release["rights_status"] == "unverified" and release["status"] == "pending"
        assert (
            not db.rpc(
                "resolve_active_evidence",
                {"p_ids": [evidence["evidence_id"]], "p_corpus_id": CORPUS, "p_tenant_id": TENANT},
            )
            .execute()
            .data
        )
        assert not qdrant.scroll(collection_name=COLLECTION, limit=10)[0]

        reviewer_id = str(uuid4())
        _approve_and_review(db, release["id"], evidence["evidence_id"], reviewer_id)
        redis.set("web-projection-reviewer", reviewer_id)
        redis.set("web-projection-release-v1", release["id"])
        redis.set("web-projection-evidence-v1", evidence["evidence_id"])
    finally:
        redis.close()
        graph.close()
        qdrant.close()
        db.session.close()  # postgrest 2.x sync client has no close(); httpx session owns the socket


def test_projection_store_outage_records_retryable_delivery():
    _assert_isolated_fixture()
    db, _, graph, redis = _clients()
    try:
        _release_id, evidence_id, _source_id = _ids(db, None, graph)
        # Why expect a failure: drain_evidence_outbox deliberately raises when any target fails
        # (so Celery failure metrics see a stuck outbox) after letting healthy targets deliver.
        # The assertion is still on the real outcome: Qdrant delivered nothing, others delivered.
        _ready_worker()
        with pytest.raises(Exception, match=r"qdrant \(.*delivered=\{'qdrant': 0,"):
            drain_evidence_outbox.apply_async(queue=BROKER_QUEUE).get(timeout=45, propagate=True)
        rows = _db_rows(db, "corpus_sync_outbox", _release_id)
        qdrant_rows = [row for row in rows if row["target_store"] == "qdrant"]
        # Why not require retry_count/last_error: the projection constructor probes Qdrant before
        # any delivery is claimed, so an outage surfaces as a task failure with the rows left
        # untouched. The real contract is "retryable, never lost": every Qdrant row is still
        # pending (not completed, not dead-lettered) and will be claimed once Qdrant returns.
        assert qdrant_rows and all(row["status"] == "pending" for row in qdrant_rows), qdrant_rows
        # The other stores were not blocked by the Qdrant outage.
        assert any(
            row["status"] == "completed" for row in rows if row["target_store"] != "qdrant"
        ), rows
        assert (
            db.rpc(
                "resolve_active_evidence",
                {"p_ids": [evidence_id], "p_corpus_id": CORPUS, "p_tenant_id": TENANT},
            )
            .execute()
            .data
        ), "canonical rights review remains authoritative during a store outage"
    finally:
        graph.close()
        redis.close()
        db.session.close()  # postgrest 2.x sync client has no close(); httpx session owns the socket


def test_recover_correct_and_withdraw_across_real_projection_worker():
    _assert_isolated_fixture()
    db, qdrant, graph, redis = _clients()
    try:
        reviewer_id = redis.get("web-projection-reviewer")
        assert reviewer_id
        release_v1, evidence_v1, _source = _ids(db, qdrant, graph)

        # Why recreate: the disposable Qdrant keeps its data on tmpfs, so stop/start (the outage)
        # wipes the collection. Production recovery restores the target store; the outbox rows
        # (the thing under test) are untouched and still pending.
        if COLLECTION not in {c.name for c in qdrant.get_collections().collections}:
            _create_collection(qdrant)
        _dispatch(repeat_until_empty=True)
        _assert_all_stores(evidence_v1, qdrant, graph, db, expected=True)
        rows_v1 = _db_rows(db, "corpus_sync_outbox", release_v1)
        assert all(row["status"] == "completed" for row in rows_v1), rows_v1

        redis.set(os.environ["WEB_INGEST_FIXTURE_VERSION_KEY"], "v2")
        corrected = _register_url_and_wait(actor=str(uuid4()))
        assert corrected["publication_state"] == "pending_review"
        releases = (
            db.table("source_releases")
            .select("id,release_version,source_identity,rights_status")
            .eq("corpus_id", CORPUS)
            .eq("source_url", URL)
            .order("release_version")
            .execute()
            .data
        )
        assert len(releases) == 2 and releases[1]["release_version"] == 2
        assert releases[0]["source_identity"] == releases[1]["source_identity"]
        [evidence_v2] = (
            db.table("canonical_evidence")
            .select("evidence_id,original_text,release_id")
            .eq("release_id", releases[1]["id"])
            .execute()
            .data
        )
        assert evidence_v2["evidence_id"] != evidence_v1
        assert (
            not db.rpc(
                "resolve_active_evidence",
                {
                    "p_ids": [evidence_v2["evidence_id"]],
                    "p_corpus_id": CORPUS,
                    "p_tenant_id": TENANT,
                },
            )
            .execute()
            .data
        )
        _approve_and_review(db, releases[1]["id"], evidence_v2["evidence_id"], reviewer_id)
        _dispatch(repeat_until_empty=True)
        _assert_all_stores(evidence_v2["evidence_id"], qdrant, graph, db, expected=True)
        assert evidence_v1 not in {
            item.evidence_id
            for item in QdrantEvidenceAdapter(
                qdrant, COLLECTION, tenant_id=TENANT, corpus_id=CORPUS
            ).search(query_dense=[1.0] + [0.0] * 1023)
        }

        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": releases[1]["id"], "p_reason": "synthetic fixture withdrawal"},
        ).execute()
        _dispatch(repeat_until_empty=True)
        _assert_all_stores(evidence_v2["evidence_id"], qdrant, graph, db, expected=False)
        final_rows = _db_rows(db, "corpus_sync_outbox", releases[1]["id"])
        assert all(row["status"] == "completed" for row in final_rows), final_rows
    finally:
        graph.close()
        qdrant.close()
        redis.close()
        db.session.close()  # postgrest 2.x sync client has no close(); httpx session owns the socket
