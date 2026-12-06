"""Synthetic real-store acceptance for multi-guru evidence isolation and ADR §7 (tests 1-9, 11-12).

Run only in the private evidence Compose project via
``run_multiguru_evidence_disposable.sh``. No hosted services or corpus records
are used. Passing this fixture proves wiring and isolation mechanics only; it
does not approve any real guru, source, rights decision, or attribution.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app.config import settings
from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    SourceType,
    make_evidence_id,
    make_source_id,
)
from domain.first_person_context import clip_text_hash
from services.evidence_adapters import MemgraphEvidenceAdapter
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)
from services.evidence_adapters.okf_projection import (
    GovernedOKFEvidenceAdapter,
    GovernedOKFProjection,
)
from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_adapters.qdrant_projection import (
    GovernedQdrantProjection,
    create_governed_collection,
)
from services.evidence_governance import (
    EvidenceGovernanceStore,
    resolve_active_candidates,
)
from services.first_person_context_store import FirstPersonContextStore
from services.guru_registry import neutral_voice_id
from services.memory.okf_store import _matches_teacher
from services.teacher_attribution import UNATTRIBUTED_TEACHER_ID, resolve_teacher_attribution
from services.tenant_context import (
    TenantContext,
    TenantScopeError,
    get_tenant_collection,
    require_governed_scope,
)
from services.unified_evidence_harness import (
    HarnessConfig,
    UnifiedEvidenceHarness,
    build_governed_evidence_harness,
)


@pytest.mark.skipif(
    os.getenv("MULTIGURU_DISPOSABLE_EVIDENCE") != "1",
    reason="Run only in the private multi-guru disposable evidence Compose project",
)
def test_unrelated_gurus_fuse_without_rights_or_tenant_leakage(monkeypatch):
    """Exercise ADR §7 tests 1-9, 11-12 against real disposable Postgres, Qdrant, and Memgraph."""
    collection = "governed_evidence_multiguru_fixture"
    tenant = f"multiguru-{uuid4()}"
    other_tenant = f"multiguru-outsider-{uuid4()}"
    corpus = f"corpus-{uuid4()}"
    other_corpus = f"corpus-{uuid4()}"
    reviewer = str(uuid4())
    # These fixture identities are intentionally unrelated; they do not describe
    # registered or approved real-world teachers.
    guru_a, guru_b = "fixture_guru_alpha", "fixture_guru_beta"
    guru_c = "fixture_guru_gamma"
    dense = [1.0, 0.0, 0.0]

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as graph,
    ):
        with graph.session() as session:
            session.run(PROJECTION_CONSTRAINT).consume()
        graph_projection = GovernedMemgraphProjection(db, graph)
        graph_projection.verify_target()

        # Test 6: Provision governed collection with is_tenant=true + mandatory indexes.
        create_governed_collection(qdrant, collection, dimension=len(dense), enable_sparse=False)
        info = qdrant.get_collection(collection)
        payload_schema = getattr(info, "payload_schema", {}) or {}
        assert "tenant_id" in payload_schema
        assert (
            getattr(getattr(payload_schema["tenant_id"], "params", None), "is_tenant", False)
            is True
        )

        store = EvidenceGovernanceStore(db)
        vector_projection = GovernedQdrantProjection(
            db,
            qdrant,
            collection,
            lambda _text: list(dense),
            embedding_model="fixture-bge-m3",
            embedding_dimension=len(dense),
        )
        okf_projection = GovernedOKFProjection(
            db, lambda _text: list(dense), embedding_model="fixture-bge-m3"
        )

        # Test 6: Embedding-profile dimension mismatch refuses to construct projection.
        with pytest.raises(ValueError, match="does not match"):
            GovernedQdrantProjection(
                db,
                qdrant,
                collection,
                lambda _text: [1.0, 0.0],
                embedding_model="wrong-model",
                embedding_dimension=1024,
            )

        def register_source(
            *,
            tenant_id: str,
            corpus_id: str,
            guru_id: str,
            uri: str,
            passages: list[tuple[str, str]],
        ):
            source_id = make_source_id(uri)
            records = [
                CanonicalEvidenceRecord(
                    evidence_id=make_evidence_id(
                        source_id=source_id,
                        source_version="1",
                        segment_version="1",
                        locator=f"span-{index}",
                        text_hash=hashlib.sha256(text.encode()).hexdigest(),
                    ),
                    source_id=source_id,
                    teacher_id=guru_id,
                    source_type=SourceType.DOCUMENT,
                    source_title=f"Synthetic source {guru_id}",
                    canonical_uri=uri,
                    original_text=text,
                    source_version="1",
                    segment_version="1",
                    content_hash=hashlib.sha256(text.encode()).hexdigest(),
                    provenance={"tags": [concept]},
                )
                for index, (concept, text) in enumerate(passages, start=1)
            ]
            checksum = hashlib.sha256("\n".join(text for _, text in passages).encode()).hexdigest()
            release = store.register_source(
                corpus_id=corpus_id,
                tenant_id=tenant_id,
                source_identity=source_id,
                source_checksum=checksum,
                spans=records,
            )
            db.rpc(
                "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
            ).execute()
            db.table("source_releases").update(
                {
                    "rights_status": "licensed",
                    "rights_basis_ref": "fixture-only",
                    "rights_holder": tenant_id,
                    "licensed_teacher_ids": [guru_id],
                }
            ).eq("id", release).execute()
            db.rpc("activate_source_release", {"p_release_id": release}).execute()
            db.table("evidence_speaker_reviews").insert(
                [
                    {
                        "evidence_id": record.evidence_id,
                        "tenant_id": tenant_id,
                        "teacher_id": guru_id,
                        "reviewer_id": reviewer,
                        "evidence_ref": f"synthetic speaker attribution for {guru_id}",
                    }
                    for record in records
                ]
            ).execute()
            db.table("evidence_graph_reviews").insert(
                [
                    {
                        "evidence_id": record.evidence_id,
                        "tenant_id": tenant_id,
                        "reviewer_id": reviewer,
                        "review_ref": "fixture/concept-review",
                        "concept_id": concept.casefold(),
                        "concept_name": concept,
                        "review_status": "approved",
                    }
                    for record, (concept, _) in zip(records, passages, strict=True)
                ]
            ).execute()
            db.table("evidence_okf_reviews").insert(
                [
                    {
                        "evidence_id": record.evidence_id,
                        "tenant_id": tenant_id,
                        "title": f"OKF {guru_id} {concept}",
                        "body": f"Synthetic OKF reflection note for {guru_id}.",
                        "concepts": [concept],
                        "reviewer_id": reviewer,
                        "review_ref": "fixture/okf-review",
                        "review_status": "approved",
                    }
                    for record, (concept, _) in zip(records, passages, strict=True)
                ]
            ).execute()
            return release, records

        # Alpha & Beta in tenant/corpus; Guru C (unrelated) in other_tenant/other_corpus.
        _, alpha_records = register_source(
            tenant_id=tenant,
            corpus_id=corpus,
            guru_id=guru_a,
            uri=f"https://example.invalid/{uuid4()}/alpha",
            passages=[
                ("reflection", "Synthetic alpha passage about reflective attention."),
                ("reflection", "Synthetic alpha passage about quiet observation."),
            ],
        )
        _, beta_records = register_source(
            tenant_id=tenant,
            corpus_id=corpus,
            guru_id=guru_b,
            uri=f"https://example.invalid/{uuid4()}/beta",
            passages=[("reflection", "Synthetic beta passage about reflective attention.")],
        )
        outsider_release, outsider_records = register_source(
            tenant_id=other_tenant,
            corpus_id=other_corpus,
            guru_id=guru_c,
            uri=f"https://example.invalid/{uuid4()}/outsider",
            passages=[("reflection", "Synthetic outsider tenant passage.")],
        )

        def drain(target: str, projection):
            for _ in range(100):
                if not store.dispatch_one(target, projection.apply):
                    return
            pytest.fail(f"Synthetic {target} projection did not drain")

        drain("qdrant", vector_projection)
        drain("memgraph", graph_projection)
        drain("okf", okf_projection)

        # Test 2: Seed an unlicensed decoy and an in-tenant P&K neutral-bucket decoy in other_tenant.
        # Neither may appear in guru_c's candidate list BEFORE canonical re-resolve.
        unlicensed_id = str(uuid4())
        neutral_decoy_id = str(uuid4())
        qdrant.upsert(
            collection_name=collection,
            points=[
                models.PointStruct(
                    id=str(uuid4()),
                    vector={"passage_dense": dense},
                    payload={
                        "tenant_id": tenant,
                        "corpus_id": corpus,
                        "evidence_id": unlicensed_id,
                        "guru_id": guru_b,
                        "source_id": str(uuid4()),
                        "source_url": "https://example.invalid/unlicensed-fixture",
                        "source_title": "Unlicensed synthetic decoy",
                        "source_release_version": "1",
                        "source_text_hash": hashlib.sha256(b"unlicensed").hexdigest(),
                        "domain_rights_status": "unverified",
                        "speaker_verified": False,
                        "verbatim_text": "Unlicensed synthetic decoy passage.",
                        "embedding_model": "fixture-bge-m3",
                    },
                ),
                models.PointStruct(
                    id=str(uuid4()),
                    vector={"passage_dense": dense},
                    payload={
                        "tenant_id": other_tenant,
                        "corpus_id": other_corpus,
                        "evidence_id": neutral_decoy_id,
                        "guru_id": neutral_voice_id(),
                        "source_id": str(uuid4()),
                        "source_url": "https://example.invalid/neutral-decoy",
                        "source_title": "Neutral voice decoy",
                        "source_release_version": "1",
                        "source_text_hash": hashlib.sha256(b"neutral").hexdigest(),
                        "domain_rights_status": "licensed",
                        "speaker_verified": True,
                        "verbatim_text": "In-tenant neutral P&K decoy.",
                        "embedding_model": "fixture-bge-m3",
                    },
                ),
            ],
            wait=True,
        )

        # Test 2 check directly at adapter discovery layer (pre-canonical re-resolve)
        q_c = QdrantEvidenceAdapter(
            qdrant,
            collection,
            tenant_id=other_tenant,
            corpus_id=other_corpus,
            expected_embedding_model="fixture-bge-m3",
            expected_embedding_dimension=len(dense),
        )
        raw_q_hits = q_c.search(query_dense=dense, teacher_id=guru_c)
        assert [h.evidence_id for h in raw_q_hits] == [outsider_records[0].evidence_id]
        assert neutral_decoy_id not in {h.evidence_id for h in raw_q_hits}

        m_c = MemgraphEvidenceAdapter(graph, tenant_id=other_tenant, corpus_id=other_corpus)
        raw_m_hits = m_c.discover_by_concepts(["reflection"], teacher_id=guru_c)
        assert [h.evidence_id for h in raw_m_hits] == [outsider_records[0].evidence_id]

        # Test 6 + 7: Governed OKF search checks embedding_model and isolates tenant/corpus.
        okf_c = GovernedOKFEvidenceAdapter(
            db, tenant_id=other_tenant, corpus_id=other_corpus, embedding_model="fixture-bge-m3"
        )
        okf_c_hits = okf_c.search(query_dense=dense, teacher_id=guru_c, raise_on_error=True)
        assert [h.evidence_id for h in okf_c_hits] == [outsider_records[0].evidence_id]

        okf_c_wrong_model = GovernedOKFEvidenceAdapter(
            db, tenant_id=other_tenant, corpus_id=other_corpus, embedding_model="other-model"
        )
        assert (
            okf_c_wrong_model.search(query_dense=dense, teacher_id=guru_c, raise_on_error=True)
            == []
        )
        assert not _matches_teacher(
            "both", guru_c, entry_tenant="oneness", requested_tenant=other_tenant
        )

        def make_harness(
            scope_tenant: str,
            scope_corpus: str,
            *,
            allowed_teachers: tuple[str, ...] = (),
        ) -> UnifiedEvidenceHarness:
            return build_governed_evidence_harness(
                qdrant_client=qdrant,
                memgraph_driver=graph,
                db_client=db,
                collection=collection,
                tenant_id=scope_tenant,
                corpus_id=scope_corpus,
                resolve_candidates=lambda ids: store.resolve(
                    ids, tenant_id=scope_tenant, corpus_id=scope_corpus
                ),
                config=HarnessConfig(
                    store_timeout_s=10,
                    min_coverage_candidates=1,
                    allowed_teachers=allowed_teachers,
                ),
                expected_embedding_model="fixture-bge-m3",
                expected_embedding_dimension=len(dense),
                include_okf_projection=True,
            )

        # Hardened G2: bare teacher_scope="both" without allowed_teachers must abstain!
        refused_both = make_harness(tenant, corpus).retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope="both", research_mode=True
        )
        assert refused_both.status == "abstained"
        assert refused_both.abstain_reason == "ambiguous_teacher_scope"

        # With explicit allowed_teachers=(guru_a, guru_b) inside same tenant, both fuse cleanly.
        harness = make_harness(tenant, corpus, allowed_teachers=(guru_a, guru_b))
        compared = harness.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope="both", research_mode=True
        )
        expected = {record.evidence_id for record in [*alpha_records, *beta_records]}
        assert compared.status == "answered"
        assert {item.evidence_id for item in compared.evidence_items} == expected
        assert unlicensed_id not in {item.evidence_id for item in compared.evidence_items}
        assert {item.teacher_id for item in compared.evidence_items} == {guru_a, guru_b}
        assert all(
            item.rights_status == "licensed" and item.speaker_verified
            for item in compared.evidence_items
        )
        assert all(
            item.source_id and item.source_url and item.source_title
            for item in compared.evidence_items
        )
        assert all(item.provenance.get("speaker_evidence_ref") for item in compared.evidence_items)
        assert len({item.evidence_id for item in compared.evidence_items}) == len(
            compared.evidence_items
        )
        alpha_fused = [item for item in compared.evidence_items if item.teacher_id == guru_a]
        assert all(
            {"qdrant", "memgraph", "okf"}.issubset(item.retrieval_lanes) for item in alpha_fused
        )
        assert compared.source_discovery["distinct_source_count"] == 2

        alpha_only = harness.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope=guru_a, research_mode=True
        )
        assert {item.evidence_id for item in alpha_only.evidence_items} == {
            item.evidence_id for item in alpha_records
        }
        assert {item.teacher_id for item in alpha_only.evidence_items} == {guru_a}

        # Test 1: Tenant-per-guru isolation under allowed_teachers=(guru_c,) and teacher_scope="both"
        outside_harness = make_harness(other_tenant, other_corpus, allowed_teachers=(guru_c,))
        outside = outside_harness.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope="both", research_mode=True
        )
        assert {item.evidence_id for item in outside.evidence_items} == {
            item.evidence_id for item in outsider_records
        }
        assert not (expected & {item.evidence_id for item in outside.evidence_items})
        assert {item.teacher_id for item in outside.evidence_items} == {guru_c}

        # Test 3: Unscoped caller fails closed in enforce mode.
        monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
        TenantContext.clear()
        with pytest.raises(TenantScopeError):
            require_governed_scope(None, corpus)
        with pytest.raises(TenantScopeError):
            asyncio.run(resolve_active_candidates([alpha_records[0].evidence_id]))
        with pytest.raises(ValueError, match="corpus ID"):
            MemgraphEvidenceAdapter(graph, tenant_id=other_tenant)
        monkeypatch.setattr(settings, "multitenancy_guard_mode", "log")

        # Test 4: Attribution / rights consistency enforced by Postgres triggers & resolver.
        with pytest.raises(
            Exception, match="does not match canonical_evidence teacher_id|belongs to"
        ):
            db.table("evidence_speaker_reviews").insert(
                {
                    "evidence_id": outsider_records[0].evidence_id,
                    "tenant_id": other_tenant,
                    "teacher_id": guru_a,  # disagrees with canonical_evidence.teacher_id == guru_c
                    "reviewer_id": reviewer,
                    "evidence_ref": "bad attribution",
                }
            ).execute()
        with pytest.raises(Exception, match="wildcard|unattributed"):
            db.table("evidence_speaker_reviews").insert(
                {
                    "evidence_id": outsider_records[0].evidence_id,
                    "tenant_id": other_tenant,
                    "teacher_id": "both",
                    "reviewer_id": reviewer,
                    "evidence_ref": "wildcard",
                }
            ).execute()
        # Rights basis not covering guru_c excludes release from resolve_active_evidence.
        db.table("source_releases").update({"licensed_teacher_ids": [guru_a]}).eq(
            "id", outsider_release
        ).execute()
        assert (
            store.resolve(
                [outsider_records[0].evidence_id],
                tenant_id=other_tenant,
                corpus_id=other_corpus,
            )
            == {}
        )
        db.table("source_releases").update({"licensed_teacher_ids": [guru_c]}).eq(
            "id", outsider_release
        ).execute()
        assert outsider_records[0].evidence_id in store.resolve(
            [outsider_records[0].evidence_id],
            tenant_id=other_tenant,
            corpus_id=other_corpus,
        )

        # Test 5: Withdrawal isolation — withdraw guru_c, drain tombstones only other_tenant,
        # leaving tenant's alpha+beta results identical before & after.
        before_alpha = [
            item.model_dump(mode="json")
            for item in harness.retrieve_and_verify(
                query="Reflection", query_dense=dense, teacher_scope=guru_a, research_mode=True
            ).evidence_items
        ]
        store.withdraw(outsider_release, "synthetic cross-tenant withdrawal test")
        drain("qdrant", vector_projection)
        drain("memgraph", graph_projection)
        drain("okf", okf_projection)

        assert (
            outside_harness.retrieve_and_verify(
                query="Reflection", query_dense=dense, teacher_scope=guru_c, research_mode=True
            ).evidence_items
            == []
        )
        assert okf_c.search(query_dense=dense, teacher_id=guru_c, raise_on_error=True) == []
        after_alpha = [
            item.model_dump(mode="json")
            for item in harness.retrieve_and_verify(
                query="Reflection", query_dense=dense, teacher_scope=guru_a, research_mode=True
            ).evidence_items
        ]
        assert before_alpha == after_alpha

        # Test 8: Legacy store & collection routing frozen to P&K oneness.
        with pytest.raises(ValueError, match="Frozen P&K collection"):
            FirstPersonContextStore(qdrant, "first_person_v13_shadow", tenant_id=other_tenant)
        monkeypatch.setattr(settings, "canonical_evidence_collection", collection)
        with pytest.raises(TenantScopeError):
            get_tenant_collection(collection, "oneness")
        with pytest.raises(TenantScopeError):
            get_tenant_collection("spiritual_wisdom_contextual", other_tenant)

        # Test 9: First-person span path for a non-P&K teacher registered in teacher_registry.
        fp_guru = f"guru_fp_{uuid4().hex[:8]}"
        fp_choice = f"choice_{fp_guru}"
        db.table("teacher_registry").insert(
            {
                "teacher_id": fp_guru,
                "tenant_id": other_tenant,
                "display_name": f"Acharya {fp_guru}",
                "confirming_review_choice": fp_choice,
                "aliases": [fp_guru],
                "status": "active",
            }
        ).execute()
        fp_vid = "abcdefghijk"
        fp_url = f"https://www.youtube.com/watch?v={fp_vid}"
        fp_text = "Non-P&K first-person timed span text."
        fp_hash = clip_text_hash(fp_text)
        fp_art_hash = hashlib.sha256(b"audio-bytes").hexdigest()
        fp_sid = make_source_id(fp_url)
        fp_eid = make_evidence_id(
            source_id=fp_sid,
            source_version="1",
            segment_version="1",
            locator="t:1000-4000",
            text_hash=fp_hash,
        )
        fp_span_payload = {
            "evidence_id": fp_eid,
            "source_id": fp_sid,
            "source_type": "video",
            "source_title": "Synthetic FP Video",
            "canonical_uri": fp_url,
            "original_text": fp_text,
            "start_time_ms": 1000,
            "end_time_ms": 4000,
            "language": "en",
            "source_version": "1",
            "transcript_version": "1",
            "segment_version": "1",
            "chunker_version": "boundary_v1:youtube_captions",
            "content_hash": fp_hash,
            "teacher_id": fp_guru,
            "source_artifact_sha256": fp_art_hash,
            # Why (fixture): register_evidence_timed_source requires reviewed
            # caption cues that resolve to exactly the span text and range.
            "caption_cues": [{"start_time_ms": 1000, "end_time_ms": 4000, "text": fp_text}],
            "first_person_span": {
                "evidence_id": fp_eid,
                "source_version": "1",
                "video_id": fp_vid,
                "source_url": fp_url,
                "verbatim_text": fp_text,
                "source_text_hash": fp_hash,
                "start_ms": 1000,
                "end_ms": 4000,
                "guru_id": fp_guru,
                "speaker_id": fp_guru,
                "speaker_verified": True,
                "rights_cleared": True,
                "voice_verification_method": "human_listen_v1",
                "speaker_verification_status": "verified",
                "reviewer_id": reviewer,
                "reviewed_at": "2026-12-06T00:00:00Z",
                "reviewed_audio_sha256": fp_art_hash,
                "review_choice": fp_choice,
                "language": "en",
                "chunker_version": "boundary_v1:youtube_captions",
                "source_artifact_sha256": fp_art_hash,
                # Why (fixture): the production timed-source guard
                # (20261205190000) requires these span coordinates on every
                # first-person span; the M4 fixture omitted them. Synthetic
                # values only -- the guard itself is untouched.
                "source_asset_id": "fixture-asset",
                "source_span_id": "fixture-span",
                "parent_unit_id": "fixture-parent",
                "turn_id": "fixture-turn",
                "word_start": 0,
                "word_end": 5,
            },
        }
        fp_rel = (
            db.rpc(
                "register_evidence_timed_source",
                {
                    "p_corpus_id": other_corpus,
                    "p_tenant_id": other_tenant,
                    "p_source_url": fp_url,
                    "p_source_identity": f"fp:{fp_vid}",
                    "p_checksum": fp_hash,
                    "p_spans": [fp_span_payload],
                },
            )
            .execute()
            .data
        )
        assert fp_rel
        # Unregistered teacher still fails closed in Postgres provenance guard.
        bad_span = {
            **fp_span_payload,
            "evidence_id": f"{fp_eid}-bad",
            "teacher_id": "unknown_guru_xyz",
            "first_person_span": {
                **fp_span_payload["first_person_span"],
                "evidence_id": f"{fp_eid}-bad",
                "guru_id": "unknown_guru_xyz",
                "speaker_id": "unknown_guru_xyz",
            },
        }
        with pytest.raises(Exception, match="unknown|mismatch|first-person"):
            db.rpc(
                "register_evidence_timed_source",
                {
                    "p_corpus_id": other_corpus,
                    "p_tenant_id": other_tenant,
                    # Why (fixture): span canonical_uri must equal the release URL, so keep
                    # the URL and vary only the identity; the old "x" suffix tripped the
                    # coordinate guard before the teacher guard under test could run.
                    "p_source_url": fp_url,
                    "p_source_identity": f"fp:{fp_vid}x",
                    "p_checksum": fp_hash,
                    "p_spans": [bad_span],
                },
            ).execute()

        # Test 11: Outage drills per tenant abstain without cross-tenant fallback.
        for _t_scope, t_teacher in ((tenant, guru_a), (other_tenant, guru_c)):
            down_harness = UnifiedEvidenceHarness(
                qdrant_adapter=SimpleNamespace(
                    search=lambda **_kw: (_ for _ in ()).throw(OSError("down"))
                ),
                resolve_candidates=lambda _ids: {},
                config=HarnessConfig(qdrant_configured=True, min_coverage_candidates=1),
            )
            down_pkg = down_harness.retrieve_and_verify(
                query="Reflection",
                query_dense=dense,
                teacher_scope=t_teacher,
                research_mode=True,
            )
            assert down_pkg.status == "abstained"
            assert down_pkg.abstain_reason == "stores_unavailable"
            assert down_pkg.evidence_items == []

        # Test 12: Ingestion attribution fails closed for unknown sources.
        _, primary, attributed = resolve_teacher_attribution(
            "https://example.invalid/new-guru-discourse",
            title="New Tradition on Quiet Attention",
            speaker="Unregistered Teacher",
        )
        assert primary == ""
        assert attributed == []
        assert UNATTRIBUTED_TEACHER_ID == "unattributed"
