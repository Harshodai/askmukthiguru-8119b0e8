"""Two-process disposable recovery proof for versioned canonical evidence projections.

The runner invokes these two tests in separate pytest containers while keeping only the
disposable PostgreSQL, Qdrant, and Memgraph services alive. Phase one commits a governed
release and review decisions but deliberately exits before starting projection consumers.
Phase two creates fresh clients, drains the durable outbox, then corrects and withdraws.

The graph projection carries document character offsets; OKF does not yet. This test
compares graph offsets to the canonical registry and checks identity, release version,
checksum, and active/tombstoned state across supported projections.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace

import pytest
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app import dependencies, telemetry_db
from app.config import settings
from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    SourceType,
    make_evidence_id,
    make_source_id,
)
from domain.first_person_context import (
    BoundaryStatus,
    CompletenessStatus,
    SourceSpan,
    SpeakerRole,
    clip_text_hash,
    make_source_span_id,
)
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)
from services.evidence_governance import EvidenceGovernanceStore
from services.first_person_canonical_adapter import (
    CanonicalFirstPersonMappingError,
    source_span_from_active_record,
)

TENANT = "versioned-replay-tenant"
CORPUS = "versioned-replay-corpus"
SOURCE_IDENTITY = "versioned-replay-source"
SOURCE_URL = "https://example.invalid/versioned-replay"
COLLECTION = "governed_evidence_versioned_replay"
REVIEWER = "00000000-0000-4000-8000-000000000071"
VECTOR = [1.0, 0.0, 0.0]
FP_VIDEO_ID = "fpvrsion001"
FP_SOURCE_URL = f"https://www.youtube.com/watch?v={FP_VIDEO_ID}"
FP_SOURCE_ID = make_source_id(FP_SOURCE_URL)
FP_SOURCE_IDENTITY = "versioned-replay-first-person"


@pytest.mark.skipif(os.getenv("VERSIONED_EVIDENCE_REPLAY") != "1", reason="disposable graph only")
def test_invalid_coordinate_delivery_withholds_old_graph_and_remains_retryable():
    snapshot = {
        "tenant_id": TENANT,
        "corpus_id": CORPUS,
        "release_id": "malformed-release",
        "evidence_id": "malformed-evidence",
        "concepts": [
            {
                "concept_id": "c",
                "name": "C",
                "review_ref": "ref",
                "reviewer_id": "reviewer",
                "reviewed_at": "2026-01-01",
            }
        ],
        "candidate": {
            "source_id": "source",
            "source_version": "1",
            "rights_status": "licensed",
            "teacher_id": "teacher",
            "text": "test",
            "provenance": {"release_checksum": "checksum", "start_char": 0, "end_char": 4},
        },
    }
    client = SimpleNamespace(
        rpc=lambda *_: SimpleNamespace(execute=lambda: SimpleNamespace(data=snapshot))
    )
    with GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as driver:
        projector = GovernedMemgraphProjection(client, driver)
        delivery = {
            "id": 1,
            "delivery_token": "fixture",
            "evidence_id": "malformed-evidence",
            "release_id": "malformed-release",
        }
        projector.apply(delivery)
        snapshot["candidate"]["provenance"]["end_char"] = 5
        delivery["id"] = 2
        for _ in range(2):
            with pytest.raises(ValueError, match="Invalid canonical character coordinates"):
                projector.apply(delivery)
            with driver.session() as session:
                row = session.run(
                    "MATCH (p:GovernedEvidenceProjection {evidence_id:$id}) "
                    "RETURN labels(p) AS labels, p.release_status AS status, p.start_char AS start",
                    id="malformed-evidence",
                ).single()
                assert "TUTeachingUnit" not in row["labels"]
                assert row["status"] is None and row["start"] is None
                assert (
                    session.run("MATCH (c:GovernedEvidenceConcept) RETURN count(c)").single()[0]
                    == 0
                )
        snapshot["candidate"]["provenance"]["end_char"] = 4
        with pytest.raises(ValueError, match="withheld projection"):
            projector.apply(delivery)
        delivery["id"] = 3
        projector.apply(delivery)
        with driver.session() as session:
            row = session.run(
                "MATCH (p:GovernedEvidenceProjection {evidence_id:$id}) "
                "RETURN labels(p) AS labels, p.release_status AS status, p.end_char AS end",
                id="malformed-evidence",
            ).single()
            assert "TUTeachingUnit" in row["labels"]
            assert row["status"] == "active" and row["end"] == 4
        snapshot["candidate"]["provenance"]["end_char"] = 5
        delivery["id"] = 2
        with pytest.raises(ValueError, match="Invalid canonical character coordinates"):
            projector.apply(delivery)
        with driver.session() as session:
            row = session.run(
                "MATCH (p:GovernedEvidenceProjection {evidence_id:$id}) "
                "RETURN p.delivery_id AS delivery_id, p.release_status AS status",
                id="malformed-evidence",
            ).single()
            assert row["delivery_id"] == 3 and row["status"] == "active"


@pytest.mark.skipif(
    os.getenv("VERSIONED_EVIDENCE_REPLAY") != "1",
    reason="Requires the private disposable evidence Compose project",
)
def test_dead_letter_is_superseded_only_by_a_strictly_newer_delivery():
    """Real outbox SQL: supersede resolves a dead letter, unblocks its source, keeps the fence.

    Runs last in the runner, after the drain tests, because it leaves undrained rows and uses
    its own sources so it cannot disturb their active-set assertions. It exercises the real
    claim/supersede functions, not the projection adapters; concurrent leases stay untested.
    """
    from postgrest.exceptions import APIError

    db = SyncPostgrestClient("http://editorial-integration-rest:3000")
    try:
        # Why (fixture): an earlier test registered a teacher for TENANT, which makes the speaker
        # review guard strict for it, so this test's reviewer teacher must be registered too.
        db.table("teacher_registry").upsert(
            {
                "tenant_id": TENANT,
                "teacher_id": "fixture-teacher",
                "display_name": "Fixture Teacher",
                "confirming_review_choice": "fixture_teacher",
                "aliases": ["fixture-teacher"],
            },
            on_conflict="tenant_id,teacher_id",
        ).execute()
        _, row_a = _register_reviewed_document(
            db,
            "Supersede fixture source A keeps its governed wording.",
            "supersede-a",
            source_identity="supersede-source-a",
            source_url="https://example.invalid/supersede-a",
        )
        _, row_b = _register_reviewed_document(
            db,
            "Supersede fixture source B is unrelated to A.",
            "supersede-b",
            source_identity="supersede-source-b",
            source_url="https://example.invalid/supersede-b",
        )

        def memgraph_rows(evidence_id):
            return (
                db.table("corpus_sync_outbox")
                .select("id,status,source_id,release_id")
                .eq("evidence_id", evidence_id)
                .eq("target_store", "memgraph")
                .order("id")
                .execute()
                .data
            )

        # Everything the registration enqueued for the other stores is irrelevant here; only
        # the memgraph lane is claimed below.
        # Registration and the review inserts each enqueue a graph event, so there are several.
        a_rows = memgraph_rows(row_a["evidence_id"])
        b_ids = {r["id"] for r in memgraph_rows(row_b["evidence_id"])}
        a0 = a_rows[0]
        for old in a_rows:
            db.table("corpus_sync_outbox").update({"status": "completed"}).eq(
                "id", old["id"]
            ).execute()

        def later_delivery(store="memgraph"):
            [inserted] = (
                db.table("corpus_sync_outbox")
                .insert(
                    {
                        "event_type": "upsert_evidence",
                        "source_id": a0["source_id"],
                        "evidence_id": row_a["evidence_id"],
                        "target_store": store,
                        "release_id": a0["release_id"],
                    }
                )
                .execute()
                .data
            )
            return inserted["id"]

        s1, s2, s3 = later_delivery(), later_delivery(), later_delivery()
        wrong_store = later_delivery("qdrant")
        db.table("corpus_sync_outbox").update(
            {"status": "dead_letter", "retry_count": 3, "last_error": "ValueError"}
        ).eq("id", s2).execute()

        def supersede(dead, successor, actor="operator@example.test", reason="corrected snapshot"):
            return db.rpc(
                "supersede_evidence_delivery",
                {
                    "p_dead_id": dead,
                    "p_successor_id": successor,
                    "p_actor": actor,
                    "p_reason": reason,
                },
            ).execute()

        def audit_rows():
            return db.table("evidence_delivery_supersessions").select("*").execute().data

        # The strict fence: equal and lower IDs, live rows, wrong lanes and blank audit text are refused.
        for dead, successor, reason, match in (
            (s2, s2, "x", "strictly higher"),
            (s2, s1, "x", "strictly higher"),
            (s1, s3, "x", "dead-lettered"),
            (s2, wrong_store, "x", "same store, source and evidence"),
            (s2, s3, "  ", "actor and a reason"),
        ):
            with pytest.raises(APIError, match=match):
                supersede(dead, successor, reason=reason)
        assert not audit_rows()
        assert {r["id"]: r["status"] for r in memgraph_rows(row_a["evidence_id"])}[
            s2
        ] == "dead_letter"

        # While the dead letter stands, s3 is blocked but the unrelated source still flows.
        claimed = []
        while rows := db.rpc("claim_evidence_delivery", {"p_store": "memgraph"}).execute().data:
            [claim] = rows
            claimed.append(claim["id"])
            assert (
                db.rpc(
                    "complete_evidence_delivery",
                    {"p_id": claim["id"], "p_token": claim["delivery_token"]},
                )
                .execute()
                .data
                is True
            )
        # Earlier tests leave other sources' rows pending, so the claimed set is a superset check.
        assert b_ids | {s1} <= set(claimed) and not {s2, s3} & set(claimed)

        assert supersede(s2, s3).data is True
        assert {r["id"]: r["status"] for r in memgraph_rows(row_a["evidence_id"])}[
            s2
        ] == "superseded"
        [audit] = audit_rows()
        assert (audit["superseded_id"], audit["successor_id"]) == (s2, s3)
        assert (
            audit["actor"] == "operator@example.test" and audit["superseded_error"] == "ValueError"
        )
        # The audit is append-only even for the service role.
        with pytest.raises(APIError, match="permission denied"):
            db.table("evidence_delivery_supersessions").update({"actor": "tampered"}).eq(
                "id", audit["id"]
            ).execute()
        with pytest.raises(APIError, match="permission denied"):
            db.table("evidence_delivery_supersessions").delete().eq("id", audit["id"]).execute()
        # Superseding is single-use, and the unblocked successor is now claimable.
        with pytest.raises(APIError, match="dead-lettered"):
            supersede(s2, s3)
        [claim] = db.rpc("claim_evidence_delivery", {"p_store": "memgraph"}).execute().data
        assert claim["id"] == s3
    finally:
        db.session.close()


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


def _first_person_record(text: str, *, evidence_version: int):
    """Synthetic persisted first-person coordinates for the version-rewrite drill."""
    checksum = hashlib.sha256(f"{evidence_version}:{text}".encode()).hexdigest()
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    transcript_hash = hashlib.sha256(f"video transcript: {text}".encode()).hexdigest()
    artifact_hash = hashlib.sha256(f"synthetic audio: {text}".encode()).hexdigest()
    evidence_id = make_evidence_id(
        source_id=FP_SOURCE_ID,
        source_version=str(evidence_version),
        segment_version="1",
        locator="t:1000-5000",
        text_hash=content_hash,
    )
    first_person_span = SourceSpan(
        corpus_version="fp-context-shadow-v1",
        guru_id="preethaji",
        video_id=FP_VIDEO_ID,
        source_asset_id=f"synthetic-audio-{evidence_version}",
        evidence_id=evidence_id,
        # Timed registration replaces this provisional version with the release
        # version in both the enclosing record and this nested payload.
        source_version="1",
        source_span_id=make_source_span_id(
            guru_id="preethaji",
            video_id=FP_VIDEO_ID,
            corpus_version="fp-context-shadow-v1",
            word_start=0,
            word_end=len(text.split()),
            transcript_hash=transcript_hash,
        ),
        parent_unit_id=f"synthetic-parent-{evidence_version}",
        turn_id=f"synthetic-turn-{evidence_version}",
        turn_index=0,
        source_span_index=0,
        start_ms=1_000,
        end_ms=5_000,
        word_start=0,
        word_end=len(text.split()),
        speaker_id="preethaji",
        speaker_role=SpeakerRole.GURU,
        speaker_verified=True,
        source_transcript_text=text,
        verbatim_text=text,
        transcript_hash=transcript_hash,
        source_text_hash=clip_text_hash(text),
        boundary_status=BoundaryStatus.VERIFIED,
        completeness_status=CompletenessStatus.COMPLETE,
        rights_cleared=True,
        domain_rights_status="licensed",
        caption_status="human_timed_source_caption",
        chunker_version="boundary_v1:source_caption_cues",
        language="en",
        voice_verification_method="human_listen_v1",
        speaker_verification_status="verified",
        reviewer_id=REVIEWER,
        reviewed_at="2026-12-05T00:00:00Z",
        review_guidelines_version="synthetic-fixture-v1",
        reviewed_audio_sha256=artifact_hash,
        review_choice="sri_preethaji",
        source_url=FP_SOURCE_URL,
        source_artifact_sha256=artifact_hash,
    )
    cues = [{"start_time_ms": 1_000, "end_time_ms": 5_000, "text": text}]
    return CanonicalEvidenceRecord(
        evidence_id=evidence_id,
        source_id=FP_SOURCE_ID,
        teacher_id="preethaji",
        source_type=SourceType.VIDEO,
        source_title="Synthetic first-person source",
        canonical_uri=FP_SOURCE_URL,
        original_text=text,
        start_time_ms=1_000,
        end_time_ms=5_000,
        language="en",
        source_version="1",
        transcript_version="1",
        segment_version="1",
        chunker_version="boundary_v1:source_caption_cues",
        content_hash=content_hash,
        provenance={
            "caption_cues": cues,
            "first_person_span": first_person_span.model_dump(mode="json"),
            "source_artifact_sha256": artifact_hash,
        },
    ), checksum


def _approve_timed_fixture_release(db, release: str, evidence_id: str) -> None:
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture permission"}
    ).eq("id", release).execute()
    db.rpc("approve_source_release", {"p_release_id": release, "p_approved_by": REVIEWER}).execute()
    db.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": evidence_id,
            "teacher_id": "preethaji",
            "reviewer_id": REVIEWER,
            "evidence_ref": "synthetic fixture speaker review",
        }
    ).execute()
    db.rpc("activate_source_release", {"p_release_id": release}).execute()


def _assert_invalid_speaker_rejected(db, speaker_id: str, review_choice: str) -> None:
    record, checksum = _first_person_record(
        f"Contradictory speaker fixture {speaker_id} {review_choice}.",
        evidence_version=1,
    )
    provenance = dict(record.provenance)
    span = dict(provenance["first_person_span"])
    span["speaker_id"] = speaker_id
    span["review_choice"] = review_choice
    provenance["first_person_span"] = span
    span_payload = provenance["first_person_span"]
    row = {
        "evidence_id": record.evidence_id,
        "source_id": record.source_id,
        "teacher_id": record.teacher_id,
        "source_type": record.source_type.value,
        "source_title": record.source_title,
        "canonical_uri": record.canonical_uri,
        "original_text": record.original_text,
        "start_time_ms": record.start_time_ms,
        "end_time_ms": record.end_time_ms,
        "language": record.language,
        "source_version": record.source_version,
        "transcript_version": record.transcript_version,
        "segment_version": record.segment_version,
        "chunker_version": record.chunker_version,
        "content_hash": record.content_hash,
        "caption_cues": provenance["caption_cues"],
        "first_person_span": span_payload,
        "source_artifact_sha256": provenance["source_artifact_sha256"],
        "locator": "t:1000-5000",
    }
    for function_name in (
        "register_evidence_source",
        "register_evidence_timed_source",
    ):
        with pytest.raises(Exception, match="first-person"):
            db.rpc(
                function_name,
                {
                    "p_corpus_id": CORPUS,
                    "p_source_url": record.canonical_uri,
                    "p_source_identity": FP_SOURCE_IDENTITY,
                    "p_checksum": checksum,
                    "p_spans": [row],
                    "p_tenant_id": TENANT,
                },
            ).execute()
        assert (
            not db.table("source_releases")
            .select("id")
            .eq("corpus_id", CORPUS)
            .eq("source_identity", FP_SOURCE_IDENTITY)
            .execute()
            .data
        )
        assert (
            not db.table("canonical_evidence")
            .select("evidence_id")
            .eq("evidence_id", record.evidence_id)
            .execute()
            .data
        )

    # The same BEFORE INSERT guard also protects direct service-role writes.
    with pytest.raises(Exception, match="first-person"):
        db.table("canonical_evidence").insert(
            {
                "evidence_id": record.evidence_id,
                "source_id": record.source_id,
                "source_type": record.source_type.value,
                "teacher_id": record.teacher_id,
                "canonical_uri": record.canonical_uri,
                "original_text": record.original_text,
                "content_hash": record.content_hash,
                "provenance": row,
            }
        ).execute()
    assert (
        not db.table("canonical_evidence")
        .select("evidence_id")
        .eq("evidence_id", record.evidence_id)
        .execute()
        .data
    )


def _assert_invalid_direct_first_person_insert(
    db, record, *, label: str, mutate_span, mutate_row=None
) -> None:
    span = deepcopy(record.provenance["first_person_span"])
    mutate_span(span)
    evidence_id = f"{record.evidence_id}-{label}"
    span["evidence_id"] = evidence_id
    row = {
        "evidence_id": evidence_id,
        "source_id": record.source_id,
        "source_type": record.source_type.value,
        "teacher_id": record.teacher_id,
        "canonical_uri": record.canonical_uri,
        "original_text": record.original_text,
        "source_version": record.source_version,
        "start_time_ms": record.start_time_ms,
        "end_time_ms": record.end_time_ms,
        "language": record.language,
        "chunker_version": record.chunker_version,
        "content_hash": record.content_hash,
        "provenance": {
            "teacher_id": record.teacher_id,
            "source_artifact_sha256": span.get("source_artifact_sha256"),
            "first_person_span": span,
        },
    }
    if mutate_row:
        mutate_row(row)
    with pytest.raises(Exception, match="first-person"):
        db.table("canonical_evidence").insert(row).execute()
    assert (
        not db.table("canonical_evidence")
        .select("evidence_id")
        .eq("evidence_id", evidence_id)
        .execute()
        .data
    )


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


@pytest.mark.skipif(
    os.getenv("VERSIONED_EVIDENCE_REPLAY") != "1",
    reason="Requires the private disposable evidence Compose project",
)
def test_timed_first_person_span_version_tracks_active_release():
    db, qdrant_context, graph = _clients()
    qdrant_context.__enter__()
    try:
        store = EvidenceGovernanceStore(db)
        # Why (fixture): M4 resolves a first-person teacher through teacher_registry for the
        # span's own tenant. TENANT is not P&K's, so it must own its "preethaji" row (the
        # production guard is unchanged); krishnaji stays unregistered here on purpose.
        db.table("teacher_registry").upsert(
            {
                "tenant_id": TENANT,
                "teacher_id": "preethaji",
                "display_name": "Sri Preethaji",
                "confirming_review_choice": "sri_preethaji",
                "aliases": ["preethaji"],
            },
            on_conflict="tenant_id,teacher_id",
        ).execute()
        _assert_invalid_speaker_rejected(db, "krishnaji", "sri_krishnaji")
        _assert_invalid_speaker_rejected(db, "speaker_17", "sri_krishnaji")
        versions = (
            (1, "Version one carries exact synthetic caption wording."),
            (2, "Version two corrects the synthetic caption wording."),
        )
        releases: dict[int, tuple[str, str, dict]] = {}
        for version, text in versions:
            record, checksum = _first_person_record(text, evidence_version=version)
            release = store.register_source(
                corpus_id=CORPUS,
                source_identity=FP_SOURCE_IDENTITY,
                tenant_id=TENANT,
                source_checksum=checksum,
                spans=[record],
                assign_timed_release_version=True,
            )
            persisted = store.get_original(record.evidence_id)
            assert persisted is not None
            expected_version = str(version)
            assert persisted["source_version"] == expected_version
            assert persisted["provenance"]["source_version"] == expected_version
            assert (
                persisted["provenance"]["first_person_span"]["source_version"] == expected_version
            )
            assert persisted["provenance"]["first_person_span"]["verbatim_text"] == text
            releases[version] = (release, record.evidence_id, persisted)

        # A pending release is not serveable until separate rights and speaker
        # decisions activate it.
        first_release, first_id, first_record = releases[1]
        assert store.resolve([first_id], tenant_id=TENANT, corpus_id=CORPUS) == {}
        _approve_timed_fixture_release(db, first_release, first_id)
        active_v1 = store.resolve([first_id], tenant_id=TENANT, corpus_id=CORPUS)[first_id]
        mapped_v1 = source_span_from_active_record(
            first_record, active_v1, tenant_id=TENANT, corpus_id=CORPUS
        )
        assert mapped_v1.source_version == "1"

        second_release, second_id, second_record = releases[2]
        assert store.resolve([second_id], tenant_id=TENANT, corpus_id=CORPUS) == {}
        _approve_timed_fixture_release(db, second_release, second_id)
        current = store.resolve([first_id, second_id], tenant_id=TENANT, corpus_id=CORPUS)
        assert first_id not in current
        assert current[second_id].source_version == "2"
        mapped_v2 = source_span_from_active_record(
            second_record, current[second_id], tenant_id=TENANT, corpus_id=CORPUS
        )
        assert mapped_v2.source_version == "2"
        with pytest.raises(CanonicalFirstPersonMappingError, match="not active"):
            source_span_from_active_record(
                first_record, current.get(first_id), tenant_id=TENANT, corpus_id=CORPUS
            )

        store.withdraw(second_release, "synthetic versioned replay withdrawal")
        assert store.resolve([second_id], tenant_id=TENANT, corpus_id=CORPUS) == {}
        with pytest.raises(CanonicalFirstPersonMappingError, match="not active"):
            source_span_from_active_record(second_record, None, tenant_id=TENANT, corpus_id=CORPUS)

        # A complete automated verdict for a recognized matching teacher does not
        # require a human blind choice. Exercise the normal store against disposable
        # Postgres so the SQL trigger and Python adapter agree on the accepted shape.
        ecapa_record, ecapa_checksum = _first_person_record(
            "Complete synthetic ECAPA provenance is accepted without a human choice.",
            evidence_version=3,
        )
        ecapa_span = deepcopy(ecapa_record.provenance["first_person_span"])
        ecapa_span["voice_verification_method"] = "ecapa_voxceleb_span_slice_v2"
        ecapa_span["speaker_verification_status"] = "verified"
        ecapa_span["voice_model_revision"] = "pinned-synthetic-ecapa-revision"
        ecapa_span["voice_calibration_id"] = "synthetic-calibration-v1"
        ecapa_span["voice_score"] = 0.91
        ecapa_span["voice_margin"] = 0.12
        ecapa_span["voice_threshold_applied"] = {
            "cosine_floor": 0.75,
            "margin_threshold": 0.08,
        }
        for key in (
            "reviewer_id",
            "reviewed_at",
            "review_guidelines_version",
            "reviewed_audio_sha256",
            "review_choice",
        ):
            ecapa_span.pop(key, None)
        ecapa_record = ecapa_record.model_copy(
            update={
                "provenance": {
                    **ecapa_record.provenance,
                    "first_person_span": ecapa_span,
                }
            }
        )
        ecapa_release = store.register_source(
            corpus_id=CORPUS,
            source_identity=FP_SOURCE_IDENTITY,
            tenant_id=TENANT,
            source_checksum=ecapa_checksum,
            spans=[ecapa_record],
            assign_timed_release_version=True,
        )
        [ecapa_row] = (
            db.table("canonical_evidence")
            .select("evidence_id,provenance")
            .eq("release_id", ecapa_release)
            .execute()
            .data
        )
        assert ecapa_row["provenance"]["first_person_span"]["speaker_verified"] is True
        assert ecapa_row["provenance"]["first_person_span"]["review_choice"] is None

        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="missing-method",
            mutate_span=lambda span: span.pop("voice_verification_method", None),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="unknown-method",
            mutate_span=lambda span: span.__setitem__("voice_verification_method", "made_up_v1"),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="malformed-ecapa",
            mutate_span=lambda span: span.pop("voice_threshold_applied", None),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-version",
            mutate_span=lambda span: span.__setitem__("source_version", "999"),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-url",
            mutate_span=lambda span: span.__setitem__(
                "source_url", "https://youtube.com/watch?v=AAAAAAAAAAA"
            ),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-text-hash",
            mutate_span=lambda span: span.__setitem__("verbatim_text", "different text"),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-time",
            mutate_span=lambda span: span.__setitem__("start_ms", span["start_ms"] + 1),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-missing-artifact-hash",
            mutate_span=lambda span: span.pop("source_artifact_sha256", None),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-null-time",
            mutate_span=lambda span: span.__setitem__("start_ms", None),
            mutate_row=lambda row: row.__setitem__("start_time_ms", None),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-string-time",
            mutate_span=lambda span: span.__setitem__("start_ms", "1000"),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-unknown-chunker",
            mutate_span=lambda span: span.__setitem__("chunker_version", "unknown_legacy"),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-string-speaker-flag",
            mutate_span=lambda span: span.__setitem__("speaker_verified", "true"),
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="binding-null-rights-flag",
            mutate_span=lambda span: span.__setitem__("rights_cleared", None),
        )
        conflict_id = f"{ecapa_record.evidence_id}-binding-teacher-conflict"
        conflict_span = deepcopy(ecapa_record.provenance["first_person_span"])
        conflict_span["evidence_id"] = conflict_id
        with pytest.raises(Exception, match="first-person"):
            db.table("canonical_evidence").insert(
                {
                    "evidence_id": conflict_id,
                    "source_id": ecapa_record.source_id,
                    "source_type": ecapa_record.source_type.value,
                    "teacher_id": "preethaji",
                    "canonical_uri": ecapa_record.canonical_uri,
                    "original_text": ecapa_record.original_text,
                    "source_version": ecapa_record.source_version,
                    "start_time_ms": ecapa_record.start_time_ms,
                    "end_time_ms": ecapa_record.end_time_ms,
                    "language": ecapa_record.language,
                    "chunker_version": ecapa_record.chunker_version,
                    "content_hash": ecapa_record.content_hash,
                    "provenance": {
                        "teacher_id": "krishnaji",
                        "source_artifact_sha256": conflict_span["source_artifact_sha256"],
                        "first_person_span": conflict_span,
                    },
                }
            ).execute()

        # The ordinary registration RPC must hit the same guard even though it
        # does not use the timed intake RPC's nested-version normalization.
        rpc_record, rpc_checksum = _first_person_record(
            "Ordinary registration rejects mismatched nested provenance.", evidence_version=4
        )
        rpc_payload = rpc_record.model_dump(mode="json")
        # Why (fixture): EvidenceGovernanceStore drops a null pdf_page_locator before the RPC
        # (the PDF-locator guard rejects the key even when null); mirror that so this call
        # reaches the first-person guard it is meant to exercise.
        if rpc_payload.get("pdf_page_locator") is None:
            rpc_payload.pop("pdf_page_locator", None)
        rpc_payload["teacher_id"] = rpc_record.teacher_id
        rpc_payload["source_artifact_sha256"] = rpc_record.provenance["source_artifact_sha256"]
        rpc_payload["first_person_span"] = deepcopy(rpc_record.provenance["first_person_span"])
        rpc_payload["first_person_span"]["source_version"] = "999"
        with pytest.raises(Exception, match="first-person"):
            db.rpc(
                "register_evidence_source",
                {
                    "p_corpus_id": CORPUS,
                    "p_source_url": rpc_record.canonical_uri,
                    "p_source_identity": "first-person-binding-guard-rpc",
                    "p_checksum": rpc_checksum,
                    "p_spans": [rpc_payload],
                    "p_tenant_id": TENANT,
                },
            ).execute()
        assert (
            not db.table("canonical_evidence")
            .select("evidence_id")
            .eq("evidence_id", rpc_record.evidence_id)
            .execute()
            .data
        )
        _assert_invalid_direct_first_person_insert(
            db,
            ecapa_record,
            label="opaque-without-choice",
            mutate_span=lambda span: (
                span.__setitem__("speaker_id", "speaker_17"),
                span.pop("review_choice", None),
            ),
        )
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
                "n.source_hash AS source_hash,n.release_id AS release_id,n.source_id AS source_id,"
                "n.start_char AS start_char,n.end_char AS end_char",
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
    [canonical] = (
        db.table("canonical_evidence")
        .select("provenance")
        .eq("evidence_id", evidence_id)
        .execute()
        .data
    )
    assert gpoint["start_char"] == canonical["provenance"].get("start_char")
    assert gpoint["end_char"] == canonical["provenance"].get("end_char")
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
            # Why (fixture): TENANT is not the P&K tenant, and the M4 speaker-review trigger
            # refuses a P&K teacher id ("krishnaji") for a foreign tenant; use a tenant-local id.
            teacher_id="fixture-teacher-b",
        )
        _drain(task)
        docs, _ = await normal_chat()
        assert {doc["evidence_id"] for doc in docs} == {v1["evidence_id"], teacher_b["evidence_id"]}
        assert {doc["teacher_id"] for doc in docs} == {"fixture-teacher", "fixture-teacher-b"}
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
                    "RETURN n.evidence_id AS evidence_id,n.release_status AS release_status,"
                    "n.start_char AS start_char,n.end_char AS end_char",
                    tenant=TENANT,
                )
            )
        assert {row["evidence_id"] for row in remaining} == {
            v1["evidence_id"],
            v2["evidence_id"],
            teacher_b["evidence_id"],
        }
        assert all(
            row["start_char"] is None and row["end_char"] is None
            for row in remaining
            if row["evidence_id"] in {v1["evidence_id"], v2["evidence_id"]}
        )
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
