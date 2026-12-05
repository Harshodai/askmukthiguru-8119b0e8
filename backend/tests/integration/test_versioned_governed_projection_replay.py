"""Two-process disposable recovery proof for versioned canonical evidence projections.

The runner invokes these two tests in separate pytest containers while keeping only the
disposable PostgreSQL, Qdrant, and Memgraph services alive. Phase one commits a governed
release and review decisions but deliberately exits before starting projection consumers.
Phase two creates fresh clients, drains the durable outbox, then corrects and withdraws.

The current Memgraph and OKF projections do not carry document character offsets. This test
therefore verifies those offsets against the canonical registry, and verifies every supported
projection attribute (canonical ID, release version/checksum, and active/tombstoned state).
It does not claim that offsets are currently replicated into every projection.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from types import SimpleNamespace

import pytest
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app import dependencies, telemetry_db
from app.config import settings
from domain.evidence_contract import CanonicalEvidenceRecord, SourceType, make_evidence_id
from services.evidence_adapters.memgraph_projection import PROJECTION_CONSTRAINT
from services.evidence_governance import EvidenceGovernanceStore

TENANT = "versioned-replay-tenant"
CORPUS = "versioned-replay-corpus"
SOURCE_IDENTITY = "versioned-replay-source"
SOURCE_URL = "https://example.invalid/versioned-replay"
COLLECTION = "governed_evidence_versioned_replay"
REVIEWER = "00000000-0000-4000-8000-000000000071"
VECTOR = [1.0, 0.0, 0.0]


def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_collection", COLLECTION)
    monkeypatch.setattr(settings, "canonical_evidence_memgraph_projection_enabled", True)
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", True)


def _clients():
    return (
        SyncPostgrestClient("http://editorial-integration-rest:3000"),
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)),
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5),
    )


def _register_reviewed_document(
    db,
    text: str,
    concept: str,
    *,
    version: int = 1,
    source_identity: str = SOURCE_IDENTITY,
    source_url: str = SOURCE_URL,
    teacher_id: str = "fixture-teacher",
):
    """Register through the production Postgres adapter, not a test-only RPC shortcut."""
    checksum = hashlib.sha256(text.encode()).hexdigest()
    span = CanonicalEvidenceRecord(
        evidence_id=make_evidence_id(
            source_id=source_identity,
            source_version=str(version),
            segment_version="1",
            locator=f"chars:0-{len(text)}",
            text_hash=checksum,
        ),
        source_id=source_identity,
        source_type=SourceType.DOCUMENT,
        source_title="Synthetic versioned evidence",
        canonical_uri=source_url,
        original_text=text,
        source_version=str(version),
        transcript_version=str(version),
        segment_version="1",
        chunker_version="boundary_v1:document_text_chars",
        content_hash=checksum,
        provenance={
            "start_char": 0,
            "end_char": len(text),
            "tags": ["versioned-replay"],
        },
    )
    release = EvidenceGovernanceStore(db).register_source(
        corpus_id=CORPUS,
        source_identity=source_identity,
        tenant_id=TENANT,
        source_checksum=checksum,
        spans=[span],
    )
    [row] = (
        db.table("canonical_evidence")
        .select("evidence_id,release_id,source_version,original_text,content_hash,provenance")
        .eq("release_id", release)
        .execute()
        .data
    )
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture permission"}
    ).eq("id", release).execute()
    db.rpc("approve_source_release", {"p_release_id": release, "p_approved_by": REVIEWER}).execute()
    db.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": row["evidence_id"],
            "teacher_id": teacher_id,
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
            "review_ref": "synthetic graph review",
            "review_status": "approved",
        }
    ).execute()
    db.table("evidence_okf_reviews").insert(
        {
            "evidence_id": row["evidence_id"],
            "tenant_id": TENANT,
            "title": concept.title(),
            "body": "Synthetic reviewed note for projection recovery.",
            "concepts": [concept],
            "reviewer_id": REVIEWER,
            "review_ref": "synthetic OKF review",
            "review_status": "approved",
        }
    ).execute()
    db.rpc("activate_source_release", {"p_release_id": release}).execute()
    return release, row


def _assert_registry_coordinates(
    db,
    release: str,
    row: dict,
    text: str,
    *,
    source_identity: str = SOURCE_IDENTITY,
):
    [source] = (
        db.table("source_releases")
        .select("release_version,content_checksum,source_identity,status")
        .eq("id", release)
        .execute()
        .data
    )
    assert source["source_identity"] == source_identity
    assert source["content_checksum"] == hashlib.sha256(text.encode()).hexdigest()
    assert row["source_version"] == str(source["release_version"])
    assert row["content_hash"] == hashlib.sha256(text.encode()).hexdigest()
    assert row["provenance"]["start_char"] == 0
    assert row["provenance"]["end_char"] == len(text)
    assert row["provenance"]["locator"] == f"chars:0-{len(text)}"
    assert row["provenance"]["tags"] == ["versioned-replay"]
    assert row["provenance"]["chunker_version"] == "boundary_v1:document_text_chars"
    return source


@pytest.mark.skipif(
    os.getenv("VERSIONED_EVIDENCE_REPLAY") != "1",
    reason="Requires the private disposable evidence Compose project",
)
def test_canonical_commit_is_left_pending_for_a_new_projection_process(monkeypatch):
    _enabled(monkeypatch)
    db, qdrant_context, graph = _clients()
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
        release, row = _register_reviewed_document(
            db, "Version one keeps its original governed wording.", "attention"
        )
        text = row["original_text"]
        source = _assert_registry_coordinates(db, release, row, text)
        queued = (
            db.table("corpus_sync_outbox")
            .select("target_store,evidence_id,status")
            .eq("release_id", release)
            .execute()
            .data
        )
        assert {item["target_store"] for item in queued} == {"qdrant", "memgraph", "okf"}
        assert {item["evidence_id"] for item in queued} == {row["evidence_id"]}
        assert all(item["status"] == "pending" for item in queued)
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
        assert source["status"] == "active"
        # Returning ends this pytest process. The runner then starts a fresh container before
        # any projection consumer is constructed or any delivery is claimed.
    finally:
        graph.close()
        qdrant_context.__exit__(None, None, None)
        db.session.close()


def _attach_consumers(monkeypatch, db, qdrant, graph):
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)

    class FixtureEmbedding:
        async def encode_single_full_async(self, _query):
            return {"dense": VECTOR, "sparse": {}}

    monkeypatch.setattr(
        dependencies,
        "get_container",
        lambda: SimpleNamespace(
            qdrant_client=qdrant,
            memgraph_driver=graph,
            embedding=FixtureEmbedding(),
        ),
    )
    from services import embedding_service

    monkeypatch.setattr(
        embedding_service,
        "get_embedding_service",
        lambda: SimpleNamespace(encode_single=lambda _text: VECTOR),
    )
    # The same real worker task is called with newly constructed clients in this process.
    from tasks.evidence_outbox_tasks import drain_evidence_outbox

    return drain_evidence_outbox


def _drain(task):
    for _ in range(12):
        counts = task.run()
        if not any(counts.values()):
            return
    pytest.fail("versioned evidence outbox did not become idle")


def _active_projection_ids(db, qdrant, graph):
    points, _ = qdrant.scroll(COLLECTION, with_payload=True, with_vectors=True, limit=100)
    qdrant_active = {
        point.payload["evidence_id"]: point.payload
        for point in points
        if point.payload.get("domain_rights_status") == "licensed" and point.vector
    }
    with graph.session() as session:
        graph_active = {
            row["evidence_id"]: row
            for row in session.run(
                "MATCH (n:GovernedEvidenceProjection:TUTeachingUnit) "
                "WHERE n.tenant_id=$tenant AND n.release_status='active' "
                "RETURN n.evidence_id AS evidence_id,n.source_version AS source_version,"
                "n.source_hash AS source_hash,n.release_id AS release_id,n.source_id AS source_id",
                tenant=TENANT,
            )
        }
    okf_active = {
        row["evidence_id"]: row
        for row in db.table("evidence_okf_projection")
        .select("evidence_id,review_id,revision_id")
        .execute()
        .data
    }
    return qdrant_active, graph_active, okf_active


def _assert_all_active(
    db, qdrant, graph, evidence_id, release_id, version, checksum, *, expected_ids=None
):
    qdrant_rows, graph_rows, okf_rows = _active_projection_ids(db, qdrant, graph)
    assert set(qdrant_rows) == set(graph_rows) == set(okf_rows)
    if expected_ids is not None:
        assert set(qdrant_rows) == expected_ids
    else:
        assert set(qdrant_rows) == {evidence_id}
    qpoint = qdrant_rows[evidence_id]
    assert qpoint["release_id"] == release_id
    assert qpoint["source_release_version"] == str(version)
    assert qpoint["source_release_checksum"] == checksum
    gpoint = graph_rows[evidence_id]
    assert gpoint["release_id"] == release_id
    assert gpoint["source_version"] == str(version)
    assert gpoint["source_hash"] == checksum
    okf_rows = (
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
    okf = next(row for row in okf_rows if row["evidence_id"] == evidence_id)
    assert okf["evidence_id"] == evidence_id
    assert okf["source_version"] == str(version)
    assert okf["source_hash"] == checksum


@pytest.mark.skipif(
    os.getenv("VERSIONED_EVIDENCE_REPLAY") != "1",
    reason="Requires the private disposable evidence Compose project",
)
@pytest.mark.asyncio
async def test_fresh_projection_consumers_resume_correct_and_withdraw_idempotently(monkeypatch):
    _enabled(monkeypatch)
    db, qdrant_context, graph = _clients()
    try:
        qdrant = qdrant_context.__enter__()
        assert db.table("source_releases").select("id").eq("corpus_id", CORPUS).execute().data
        assert COLLECTION in {item.name for item in qdrant.get_collections().collections}
        assert qdrant.count(COLLECTION, exact=True).count == 0
        reopened_store = EvidenceGovernanceStore(db)
        [persisted_v1] = (
            db.table("canonical_evidence")
            .select("evidence_id,original_text")
            .eq("source_id", SOURCE_IDENTITY)
            .eq("source_version", "1")
            .execute()
            .data
        )
        assert reopened_store.get_original(persisted_v1["evidence_id"])["original_text"] == (
            "Version one keeps its original governed wording."
        )
        assert (
            reopened_store.resolve(
                [persisted_v1["evidence_id"]], tenant_id=TENANT, corpus_id=CORPUS
            )[persisted_v1["evidence_id"]].text
            == persisted_v1["original_text"]
        )
        task = _attach_consumers(monkeypatch, db, qdrant, graph)
        _drain(task)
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
        first_text = "Version one keeps its original governed wording."
        _assert_registry_coordinates(db, release1["id"], v1, first_text)
        _assert_all_active(
            db, qdrant, graph, v1["evidence_id"], release1["id"], 1, release1["content_checksum"]
        )
        from services.chat_evidence import retrieve_teaching_documents

        scope = SimpleNamespace(tenant_id=TENANT, corpus_id=CORPUS, teacher_id=None)

        async def normal_chat():
            return await retrieve_teaching_documents(
                "Which teaching explains attention?", scope, [], budget_s=8.0
            )

        # The real production chat retrieval function reads this disposable candidate collection.
        docs, trace = await normal_chat()
        assert {doc["evidence_id"] for doc in docs} == {v1["evidence_id"]}
        assert trace["retrieved_count"] == 1
        # Replaying the actual worker is a no-op: no duplicate active canonical identities.
        _drain(task)
        assert _active_projection_ids(db, qdrant, graph)[0].keys() == {v1["evidence_id"]}

        # A second reviewed teacher is independently discoverable in the same release set.
        _teacher_b_release, teacher_b = _register_reviewed_document(
            db,
            "A second teacher offers a complementary reflection on attention.",
            "attention",
            source_identity="versioned-replay-source-teacher-b",
            source_url="https://example.invalid/versioned-replay/teacher-b",
            teacher_id="krishnaji",
        )
        _drain(task)
        docs, _ = await normal_chat()
        assert {doc["evidence_id"] for doc in docs} == {v1["evidence_id"], teacher_b["evidence_id"]}
        assert {doc["teacher_id"] for doc in docs} == {"fixture-teacher", "krishnaji"}
        _assert_all_active(
            db,
            qdrant,
            graph,
            teacher_b["evidence_id"],
            _teacher_b_release,
            1,
            hashlib.sha256(teacher_b["original_text"].encode()).hexdigest(),
            expected_ids={v1["evidence_id"], teacher_b["evidence_id"]},
        )

        release2, v2 = _register_reviewed_document(
            db,
            "Version two corrects the wording and keeps its own source coordinates.",
            "listening",
            version=2,
        )
        second_text = v2["original_text"]
        source2 = _assert_registry_coordinates(db, release2, v2, second_text)
        # Activation updates Postgres before the outbox has replaced the old Qdrant point.
        # The normal runtime resolver must exclude stale v1 even while it is still searchable.
        stale_points, _ = qdrant.scroll(
            COLLECTION,
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="evidence_id", match=models.MatchValue(value=v1["evidence_id"])
                    )
                ]
            ),
            with_payload=True,
            with_vectors=True,
            limit=10,
        )
        assert stale_points and stale_points[0].payload["domain_rights_status"] == "licensed"
        docs_before_projection, _ = await normal_chat()
        assert {doc["evidence_id"] for doc in docs_before_projection} == {teacher_b["evidence_id"]}
        _drain(task)
        assert source2["release_version"] == 2
        original = (
            db.table("canonical_evidence")
            .select("evidence_id,release_id,source_version,original_text,content_hash,provenance")
            .eq("evidence_id", v1["evidence_id"])
            .single()
            .execute()
            .data
        )
        assert original["original_text"] == first_text
        assert original["source_version"] == "1"
        assert original["release_id"] == release1["id"]
        _assert_all_active(
            db,
            qdrant,
            graph,
            v2["evidence_id"],
            release2,
            2,
            source2["content_checksum"],
            expected_ids={v2["evidence_id"], teacher_b["evidence_id"]},
        )
        assert not _active_projection_ids(db, qdrant, graph)[0].get(v1["evidence_id"])
        docs_after_projection, _ = await normal_chat()
        assert {doc["evidence_id"] for doc in docs_after_projection} == {
            v2["evidence_id"],
            teacher_b["evidence_id"],
        }

        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": release2, "p_reason": "synthetic versioned replay withdrawal"},
        ).execute()
        # Likewise, withdrawal is effective immediately through canonical DB resolution,
        # before asynchronous projections have consumed the tombstone.
        docs_before_withdrawal_projection, _ = await normal_chat()
        assert {doc["evidence_id"] for doc in docs_before_withdrawal_projection} == {
            teacher_b["evidence_id"]
        }
        _drain(task)
        qdrant_rows, graph_rows, okf_rows = _active_projection_ids(db, qdrant, graph)
        assert set(qdrant_rows) == set(graph_rows) == set(okf_rows) == {teacher_b["evidence_id"]}
        points, _ = qdrant.scroll(COLLECTION, with_payload=True, with_vectors=True, limit=100)
        tombstones = {point.payload["evidence_id"]: point for point in points}
        assert {v1["evidence_id"], v2["evidence_id"], teacher_b["evidence_id"]} <= set(tombstones)
        for evidence_id in (v1["evidence_id"], v2["evidence_id"]):
            assert tombstones[evidence_id].payload["domain_rights_status"] == "unverified"
            assert not tombstones[evidence_id].vector
        assert tombstones[teacher_b["evidence_id"]].payload["domain_rights_status"] == "licensed"
        with graph.session() as session:
            remaining = list(
                session.run(
                    "MATCH (n:GovernedEvidenceProjection) WHERE n.tenant_id=$tenant "
                    "RETURN n.evidence_id AS evidence_id,n.release_status AS release_status",
                    tenant=TENANT,
                )
            )
        assert {row["evidence_id"] for row in remaining} == {
            v1["evidence_id"],
            v2["evidence_id"],
            teacher_b["evidence_id"],
        }
        assert all(
            row["release_status"] is None
            for row in remaining
            if row["evidence_id"] in {v1["evidence_id"], v2["evidence_id"]}
        )
        history = (
            db.table("canonical_evidence")
            .select("evidence_id,release_id,source_version,original_text")
            .in_("evidence_id", [v1["evidence_id"], v2["evidence_id"]])
            .execute()
            .data
        )
        assert {
            (row["evidence_id"], row["source_version"], row["original_text"]) for row in history
        } == {
            (v1["evidence_id"], "1", first_text),
            (v2["evidence_id"], "2", second_text),
        }
        _drain(task)
        assert _active_projection_ids(db, qdrant, graph)[0].keys() == {teacher_b["evidence_id"]}
    finally:
        graph.close()
        qdrant_context.__exit__(None, None, None)
        db.session.close()
