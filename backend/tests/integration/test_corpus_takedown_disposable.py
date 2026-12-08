"""Disposable Qdrant + Redis + PostgreSQL integration tests for CorpusTakedownEngine."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
import redis as redis_lib
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app.config import settings
from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    SourceType,
    make_evidence_id,
)
from services.corpus_takedown import CorpusTakedownEngine
from services.evidence_governance import EvidenceGovernanceStore
from services.tenant_context import TenantScopeError

TENANT_A = "takedown-tenant-a"
TENANT_B = "takedown-tenant-b"
CORPUS_A = "takedown-corpus-a"
CORPUS_B = "takedown-corpus-b"
# Non-frozen name: frozen first_person* collections are default-scope only (own test below).
FP_COLLECTION = "alias_target_takedown_test"
GOVERNED_COLLECTION = "governed_evidence_takedown_test"
TARGET_VIDEO = "vid-takedown-001"
KEEP_VIDEO = "vid-keep-002"
USER_ID = "81818181-1111-4111-8111-111111111111"
REVIEWER_ID = "00000000-0000-4000-8000-000000000071"


def _create_collection(qdrant: QdrantClient, name: str) -> None:
    if name in {c.name for c in qdrant.get_collections().collections}:
        qdrant.delete_collection(name)
    qdrant.create_collection(
        name,
        vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE),
    )
    for field in ("video_id", "source_url", "source_identity", "url", "tenant_id", "corpus_id"):
        qdrant.create_payload_index(
            collection_name=name,
            field_name=field,
            field_schema=models.PayloadSchemaType.KEYWORD,
        )


def _seed_governed_span(
    db: SyncPostgrestClient,
    *,
    tenant_id: str,
    corpus_id: str,
    source_identity: str,
    video_id: str,
) -> str:
    text = f"Canonical citation text for {tenant_id} {video_id}."
    checksum = hashlib.sha256(f"{tenant_id}:{corpus_id}:{text}".encode()).hexdigest()
    content_hash = hashlib.sha256(text.encode()).hexdigest()
    ev_id = make_evidence_id(
        source_id=source_identity,
        source_version="1",
        segment_version="1",
        locator=f"chars:0-{len(text)}",
        text_hash=content_hash,
    )
    span = CanonicalEvidenceRecord(
        evidence_id=ev_id,
        source_id=source_identity,
        source_type=SourceType.DOCUMENT,
        source_title="Disposable takedown source",
        canonical_uri=f"https://example.invalid/{tenant_id}/{video_id}",
        original_text=text,
        source_version="1",
        transcript_version="1",
        segment_version="1",
        chunker_version="boundary_v1:document_text_chars",
        content_hash=content_hash,
        provenance={"start_char": 0, "end_char": len(text)},
    )
    rel_id = EvidenceGovernanceStore(db).register_source(
        corpus_id=corpus_id,
        source_identity=source_identity,
        tenant_id=tenant_id,
        source_checksum=checksum,
        spans=[span],
    )
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "disposable fixture"}
    ).eq("id", rel_id).execute()
    db.rpc(
        "approve_source_release", {"p_release_id": rel_id, "p_approved_by": REVIEWER_ID}
    ).execute()
    db.rpc("activate_source_release", {"p_release_id": rel_id}).execute()
    return ev_id


@pytest.mark.skipif(
    os.getenv("CORPUS_TAKEDOWN_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence Compose project",
)
def test_corpus_takedown_multipage_scoped_and_partial_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "canonical_evidence_collection", GOVERNED_COLLECTION)

    db = SyncPostgrestClient("http://editorial-integration-rest:3000")
    r_cli = redis_lib.from_url("redis://chat-redis:6379/15", decode_responses=True)
    with closing(QdrantClient(url="http://qdrant:6333", timeout=30)) as qdrant:
        try:
            r_cli.flushdb()
            _create_collection(qdrant, FP_COLLECTION)
            _create_collection(qdrant, GOVERNED_COLLECTION)
            qdrant.update_collection_aliases(
                change_aliases_operations=[
                    models.CreateAliasOperation(
                        create_alias=models.CreateAlias(
                            collection_name=FP_COLLECTION,
                            alias_name="first_person",
                        )
                    )
                ]
            )

            # 1. Seed >1050 Qdrant points in GOVERNED_COLLECTION for (TENANT_A, CORPUS_A)
            #    plus cross-tenant points and unrelated video points.
            target_a_ids: list[str] = []
            points_batch: list[models.PointStruct] = []
            for idx in range(1060):
                pid = str(uuid4())
                target_a_ids.append(pid)
                points_batch.append(
                    models.PointStruct(
                        id=pid,
                        vector=[1.0, 0.0, 0.0],
                        payload={
                            "video_id": TARGET_VIDEO,
                            "tenant_id": TENANT_A,
                            "corpus_id": CORPUS_A,
                            "quality_status": "active",
                            "rights_status": "licensed",
                            "seq": idx,
                        },
                    )
                )
                if len(points_batch) == 250:
                    qdrant.upsert(GOVERNED_COLLECTION, points=points_batch, wait=True)
                    points_batch = []
            if points_batch:
                qdrant.upsert(GOVERNED_COLLECTION, points=points_batch, wait=True)

            tenant_b_point_id = str(uuid4())
            keep_a_point_id = str(uuid4())
            qdrant.upsert(
                GOVERNED_COLLECTION,
                points=[
                    models.PointStruct(
                        id=tenant_b_point_id,
                        vector=[0.0, 1.0, 0.0],
                        payload={
                            "video_id": TARGET_VIDEO,
                            "tenant_id": TENANT_B,
                            "corpus_id": CORPUS_B,
                            "quality_status": "active",
                            "rights_status": "licensed",
                        },
                    ),
                    models.PointStruct(
                        id=keep_a_point_id,
                        vector=[0.0, 0.0, 1.0],
                        payload={
                            "video_id": KEEP_VIDEO,
                            "tenant_id": TENANT_A,
                            "corpus_id": CORPUS_A,
                            "quality_status": "active",
                            "rights_status": "licensed",
                        },
                    ),
                ],
                wait=True,
            )

            # Seed alias-resolved collection too
            fp_target_id = str(uuid4())
            qdrant.upsert(
                FP_COLLECTION,
                points=[
                    models.PointStruct(
                        id=fp_target_id,
                        vector=[1.0, 0.0, 0.0],
                        payload={
                            "video_id": TARGET_VIDEO,
                            "tenant_id": TENANT_A,
                            "corpus_id": CORPUS_A,
                            "quality_status": "active",
                            "rights_status": "licensed",
                        },
                    )
                ],
                wait=True,
            )

            # 2. Seed Redis cache and seen-clip sets
            cache_hit_key = "exact:cache:takedown-hit"
            cache_keep_key = "exact:cache:takedown-keep"
            seen_key_a = f"fp_seen:{TENANT_A}:{USER_ID}:videos"
            seen_key_b = f"fp_seen:{TENANT_B}:{USER_ID}:videos"
            r_cli.set(cache_hit_key, json.dumps({"video_id": TARGET_VIDEO, "text": "cached"}))
            r_cli.set(cache_keep_key, json.dumps({"video_id": KEEP_VIDEO, "text": "keep"}))
            r_cli.sadd(seen_key_a, TARGET_VIDEO, KEEP_VIDEO)
            r_cli.sadd(seen_key_b, TARGET_VIDEO)

            # 3. Seed >520 Postgres message_citations (multi-page >500) with tenant/corpus anchors
            ev_a = _seed_governed_span(
                db,
                tenant_id=TENANT_A,
                corpus_id=CORPUS_A,
                source_identity=f"src-{TARGET_VIDEO}-a",
                video_id=TARGET_VIDEO,
            )
            ev_b = _seed_governed_span(
                db,
                tenant_id=TENANT_B,
                corpus_id=CORPUS_B,
                source_identity=f"src-{TARGET_VIDEO}-b",
                video_id=TARGET_VIDEO,
            )
            conv_a = str(uuid4())
            conv_b = str(uuid4())
            msg_a = str(uuid4())
            msg_b = str(uuid4())
            db.table("conversations").insert(
                [
                    {
                        "id": conv_a,
                        "user_id": USER_ID,
                        "title": "Tenant A conv",
                        "tenant_id": TENANT_A,
                    },
                    {
                        "id": conv_b,
                        "user_id": USER_ID,
                        "title": "Tenant B conv",
                        "tenant_id": TENANT_B,
                    },
                ]
            ).execute()
            db.table("chat_messages").insert(
                [
                    {"id": msg_a, "conversation_id": conv_a, "role": "guru", "content": "A"},
                    {"id": msg_b, "conversation_id": conv_b, "role": "guru", "content": "B"},
                ]
            ).execute()

            citation_a_ids: list[str] = []
            citation_rows: list[dict] = []
            for idx in range(530):
                cid = str(uuid4())
                citation_a_ids.append(cid)
                citation_rows.append(
                    {
                        "id": cid,
                        "message_id": msg_a,
                        "span_id": ev_a,
                        "video_id": TARGET_VIDEO,
                        "guru_id": "preethaji",
                        "start_ms": idx * 10,
                        "end_ms": idx * 10 + 5,
                        "verbatim_text": "quote",
                        "source_text_hash": "h",
                    }
                )
                if len(citation_rows) == 200:
                    db.table("message_citations").insert(citation_rows).execute()
                    citation_rows = []
            if citation_rows:
                db.table("message_citations").insert(citation_rows).execute()

            citation_b_id = str(uuid4())
            citation_keep_id = str(uuid4())
            db.table("message_citations").insert(
                [
                    {
                        "id": citation_b_id,
                        "message_id": msg_b,
                        "span_id": ev_b,
                        "video_id": TARGET_VIDEO,
                        "guru_id": "preethaji",
                        "start_ms": 0,
                        "end_ms": 5,
                        "verbatim_text": "quote-b",
                        "source_text_hash": "h",
                    },
                    {
                        "id": citation_keep_id,
                        "message_id": msg_a,
                        "span_id": None,
                        "video_id": KEEP_VIDEO,
                        "guru_id": "preethaji",
                        "start_ms": 0,
                        "end_ms": 5,
                        "verbatim_text": "quote-keep",
                        "source_text_hash": "h",
                    },
                ]
            ).execute()

            audit_path = tmp_path / "takedowns.jsonl"
            engine = CorpusTakedownEngine(
                qdrant_client=qdrant,
                redis_client=r_cli,
                supabase_client=db,
                audit_log_path=audit_path,
            )

            # Governed posture without explicit scope must fail closed before touching any store.
            with pytest.raises(TenantScopeError):
                engine.takedown(TARGET_VIDEO, "missing scope")

            # Execute real scoped multi-page takedown for (TENANT_A, CORPUS_A).
            report = engine.takedown(
                TARGET_VIDEO,
                "owner legal revocation",
                tenant_id=TENANT_A,
                corpus_id=CORPUS_A,
            )
            assert report["success"] is True
            assert report["audit_persisted"] is True
            assert report["qdrant"]["matched_points"] == 1061
            assert report["qdrant"]["quarantined_points"] == 1061
            assert set(report["qdrant"]["collections_affected"]) == {
                FP_COLLECTION,
                GOVERNED_COLLECTION,
            }
            assert report["database"]["marked_withdrawn"] == 530

            # Verify every single Qdrant point in TENANT_A/CORPUS_A is quarantined,
            # while TENANT_B and KEEP_VIDEO remain untouched.
            for idx in range(0, len(target_a_ids), 250):
                pts = qdrant.retrieve(
                    GOVERNED_COLLECTION, ids=target_a_ids[idx : idx + 250], with_payload=True
                )
                assert all(
                    p.payload["quality_status"] == "quarantined"
                    and p.payload["rights_status"] == "revoked"
                    for p in pts
                )
            [fp_pt] = qdrant.retrieve(FP_COLLECTION, ids=[fp_target_id], with_payload=True)
            assert fp_pt.payload["quality_status"] == "quarantined"
            assert fp_pt.payload["rights_status"] == "revoked"

            [untouched_b] = qdrant.retrieve(
                GOVERNED_COLLECTION, ids=[tenant_b_point_id], with_payload=True
            )
            assert untouched_b.payload["quality_status"] == "active"
            assert untouched_b.payload["rights_status"] == "licensed"

            [untouched_keep] = qdrant.retrieve(
                GOVERNED_COLLECTION, ids=[keep_a_point_id], with_payload=True
            )
            assert untouched_keep.payload["quality_status"] == "active"

            # Verify Redis deletions & tenant-scoped seen set preservation.
            assert r_cli.exists(cache_hit_key) == 0
            assert r_cli.exists(cache_keep_key) == 1
            assert not r_cli.sismember(seen_key_a, TARGET_VIDEO)
            assert r_cli.sismember(seen_key_a, KEEP_VIDEO)
            assert r_cli.sismember(seen_key_b, TARGET_VIDEO)

            # Verify Postgres citations across all pages.
            a_rows = (
                db.table("message_citations")
                .select("id,withdrawn_by_source")
                .eq("video_id", TARGET_VIDEO)
                .eq("message_id", msg_a)
                .limit(600)
                .execute()
                .data
            )
            assert len(a_rows) == 530
            assert all(row["withdrawn_by_source"] is True for row in a_rows)

            [b_row] = (
                db.table("message_citations")
                .select("withdrawn_by_source")
                .eq("id", citation_b_id)
                .execute()
                .data
            )
            assert b_row["withdrawn_by_source"] is False
            [keep_row] = (
                db.table("message_citations")
                .select("withdrawn_by_source")
                .eq("id", citation_keep_id)
                .execute()
                .data
            )
            assert keep_row["withdrawn_by_source"] is False

            # Verify audit log persisted and matches report.
            lines = audit_path.read_text(encoding="utf-8").splitlines()
            assert len(lines) == 1
            assert json.loads(lines[0])["qdrant"]["quarantined_points"] == 1061

            # Partial failure 1: unreachable Qdrant fails closed (success=False).
            with closing(QdrantClient(url="http://127.0.0.1:1", timeout=1)) as dead_qdrant:
                broken_q_engine = CorpusTakedownEngine(
                    qdrant_client=dead_qdrant,
                    redis_client=r_cli,
                    supabase_client=db,
                    audit_log_path=tmp_path / "partial_q.jsonl",
                )
                partial_q = broken_q_engine.takedown(
                    TARGET_VIDEO,
                    "partial failure probe",
                    tenant_id=TENANT_A,
                    corpus_id=CORPUS_A,
                )
                assert partial_q["success"] is False
                assert "error" in partial_q["qdrant"]
                assert partial_q["audit_persisted"] is True

            # Partial failure 2: unwritable audit path fails closed (success=False).
            dir_audit = tmp_path / "audit_is_dir"
            dir_audit.mkdir()
            broken_audit_engine = CorpusTakedownEngine(
                qdrant_client=qdrant,
                redis_client=r_cli,
                supabase_client=db,
                audit_log_path=dir_audit,
            )
            partial_a = broken_audit_engine.takedown(
                KEEP_VIDEO,
                "audit failure probe",
                tenant_id=TENANT_A,
                corpus_id=CORPUS_A,
            )
            assert partial_a["audit_persisted"] is False
            assert partial_a["success"] is False
            assert "audit_error" in partial_a
        finally:
            r_cli.close()
            db.session.close()


@pytest.mark.skipif(
    os.getenv("CORPUS_TAKEDOWN_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence Compose project",
)
def test_corpus_takedown_frozen_legacy_points_without_scope_payload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Frozen legacy FP points have NO tenant/corpus fields; the takedown must still hit them."""
    monkeypatch.setattr(settings, "canonical_evidence_collection", GOVERNED_COLLECTION)
    legacy = "first_person_v13_shadow_takedown_test"
    db = SyncPostgrestClient("http://editorial-integration-rest:3000")
    r_cli = redis_lib.from_url("redis://chat-redis:6379/15", decode_responses=True)
    with closing(QdrantClient(url="http://qdrant:6333", timeout=30)) as qdrant:
        try:
            r_cli.flushdb()
            _create_collection(qdrant, legacy)
            ids = [str(uuid4()) for _ in range(300)]  # > one scroll page (256)
            qdrant.upsert(
                legacy,
                points=[
                    models.PointStruct(
                        id=i,
                        vector=[1.0, 0.0, 0.0],
                        payload={"video_id": TARGET_VIDEO, "quality_status": "active"},
                    )
                    for i in ids
                ],
                wait=True,
            )
            engine = CorpusTakedownEngine(
                qdrant_client=qdrant,
                redis_client=r_cli,
                supabase_client=db,
                audit_log_path=tmp_path / "legacy.jsonl",
            )
            # Any other scope on a frozen collection refuses (fails), touching nothing.
            bad = engine.takedown(
                TARGET_VIDEO,
                "wrong scope",
                collections=(legacy,),
                tenant_id=TENANT_A,
                corpus_id=CORPUS_A,
            )
            assert bad["success"] is False
            assert qdrant.retrieve(legacy, ids=ids[:1])[0].payload["quality_status"] == "active"

            report = engine.takedown(
                TARGET_VIDEO,
                "legacy revocation",
                collections=(legacy,),
                tenant_id=settings.default_tenant_id or "oneness",
                corpus_id=settings.default_corpus_id or "askmukthiguru",
            )
            assert report["success"] is True
            assert report["qdrant"]["matched_by_collection"] == {legacy: 300}
            got = qdrant.retrieve(legacy, ids=ids, with_payload=True)
            assert len(got) == 300
            assert all(p.payload["quality_status"] == "quarantined" for p in got)
        finally:
            r_cli.flushdb()
            qdrant.delete_collection(legacy)
