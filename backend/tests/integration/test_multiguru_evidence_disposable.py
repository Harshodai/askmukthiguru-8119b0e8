"""Synthetic real-store acceptance for cross-guru evidence fusion and isolation.

Run only in the private evidence Compose project via
``run_multiguru_evidence_disposable.sh``. No hosted services or corpus records
are used. Passing this fixture proves wiring and isolation mechanics only; it
does not approve any real guru, source, rights decision, or attribution.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from uuid import uuid4

import pytest
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    SourceType,
    make_evidence_id,
    make_source_id,
)
from services.evidence_adapters import MemgraphEvidenceAdapter
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)
from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection
from services.evidence_governance import EvidenceGovernanceStore
from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness


@pytest.mark.skipif(
    os.getenv("MULTIGURU_DISPOSABLE_EVIDENCE") != "1",
    reason="Run only in the private multi-guru disposable evidence Compose project",
)
def test_unrelated_gurus_fuse_without_rights_or_tenant_leakage():
    """Fuse source-backed records while keeping guru, rights, and tenant boundaries."""
    collection = "governed_evidence_multiguru_fixture"
    tenant = f"multiguru-{uuid4()}"
    other_tenant = f"multiguru-outsider-{uuid4()}"
    corpus = f"corpus-{uuid4()}"
    other_corpus = f"corpus-{uuid4()}"
    reviewer = str(uuid4())
    # These fixture identities are intentionally unrelated; they do not describe
    # registered or approved real-world teachers.
    guru_a, guru_b = "fixture_guru_alpha", "fixture_guru_beta"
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
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=len(dense), distance=models.Distance.COSINE)
            },
        )

        store = EvidenceGovernanceStore(db)
        vector_projection = GovernedQdrantProjection(
            db, qdrant, collection, lambda _text: list(dense)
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
            db.rpc("approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}).execute()
            db.table("source_releases").update(
                {"rights_status": "licensed", "rights_basis_ref": "fixture-only"}
            ).eq("id", release).execute()
            db.rpc("activate_source_release", {"p_release_id": release}).execute()
            db.table("evidence_speaker_reviews").insert([
                {
                    "evidence_id": record.evidence_id,
                    "teacher_id": guru_id,
                    "reviewer_id": reviewer,
                    "evidence_ref": f"synthetic speaker attribution for {guru_id}",
                }
                for record in records
            ]).execute()
            db.table("evidence_graph_reviews").insert([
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
            ]).execute()
            return release, records

        # Alpha contributes two passages from one source lineage; Beta contributes
        # another source. A separate tenant contributes a tempting third result.
        _, alpha_records = register_source(
            tenant_id=tenant, corpus_id=corpus, guru_id=guru_a,
            uri=f"https://example.invalid/{uuid4()}/alpha",
            passages=[
                ("reflection", "Synthetic alpha passage about reflective attention."),
                ("reflection", "Synthetic alpha passage about quiet observation."),
            ],
        )
        _, beta_records = register_source(
            tenant_id=tenant, corpus_id=corpus, guru_id=guru_b,
            uri=f"https://example.invalid/{uuid4()}/beta",
            passages=[("reflection", "Synthetic beta passage about reflective attention.")],
        )
        _, outsider_records = register_source(
            tenant_id=other_tenant, corpus_id=other_corpus, guru_id=guru_b,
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

        # Seed an unlicensed payload decoy in the local index. The adapter must
        # filter it before canonical hydration or output packaging.
        unlicensed_id = str(uuid4())
        qdrant.upsert(
            collection_name=collection,
            points=[models.PointStruct(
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
                },
            )],
            wait=True,
        )

        def make_harness(scope_tenant: str, scope_corpus: str):
            return UnifiedEvidenceHarness(
                qdrant_adapter=QdrantEvidenceAdapter(
                    qdrant, collection, tenant_id=scope_tenant, corpus_id=scope_corpus
                ),
                memgraph_adapter=MemgraphEvidenceAdapter(graph, tenant_id=scope_tenant),
                resolve_candidates=lambda ids: store.resolve(
                    ids, tenant_id=scope_tenant, corpus_id=scope_corpus
                ),
                config=HarnessConfig(store_timeout_s=10, min_coverage_candidates=99),
            )

        harness = make_harness(tenant, corpus)
        compared = harness.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope="both", research_mode=True
        )
        expected = {record.evidence_id for record in [*alpha_records, *beta_records]}
        assert compared.status == "answered"
        assert {item.evidence_id for item in compared.evidence_items} == expected
        assert unlicensed_id not in {item.evidence_id for item in compared.evidence_items}
        assert {item.teacher_id for item in compared.evidence_items} == {guru_a, guru_b}
        assert all(item.rights_status == "licensed" and item.speaker_verified for item in compared.evidence_items)
        assert all(item.source_id and item.source_url and item.source_title for item in compared.evidence_items)
        assert all(item.provenance.get("speaker_evidence_ref") for item in compared.evidence_items)
        assert len({item.evidence_id for item in compared.evidence_items}) == len(compared.evidence_items)
        # Multi-store copies collapse to one canonical ID, with both discovery lanes retained.
        alpha_fused = [item for item in compared.evidence_items if item.teacher_id == guru_a]
        assert all({"qdrant", "memgraph"}.issubset(item.retrieval_lanes) for item in alpha_fused)
        # Two passages from one canonical source are one lineage, not independent sources.
        assert compared.source_discovery["distinct_source_count"] == 2

        alpha_only = harness.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope=guru_a, research_mode=True
        )
        assert {item.evidence_id for item in alpha_only.evidence_items} == {
            item.evidence_id for item in alpha_records
        }
        assert {item.teacher_id for item in alpha_only.evidence_items} == {guru_a}
        assert "label" not in alpha_only.source_discovery
        assert len({item.source_id for item in alpha_only.evidence_items}) == 1

        outside = make_harness(other_tenant, other_corpus).retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope=guru_b, research_mode=True
        )
        assert {item.evidence_id for item in outside.evidence_items} == {
            item.evidence_id for item in outsider_records
        }
        assert not (expected & {item.evidence_id for item in outside.evidence_items})
        assert {item.teacher_id for item in outside.evidence_items} == {guru_b}
