"""Disposable multi-store checks extending Part B against real Postgres/Qdrant/Memgraph/Redis."""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app import dependencies, telemetry_db
from app.config import settings
from rag.nodes.retrieval import retrieve_documents
from services.evidence_adapters import MemgraphEvidenceAdapter
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection
from services.evidence_governance import EvidenceGovernanceStore
from services.tenant_context import TenantContext
from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("CHAT_DISPOSABLE_EVIDENCE") != "1",
    reason="Run in the private evidence Compose project",
)
async def test_chat_retrieval_preserves_tagless_governed_span_and_survives_qdrant_outage(
    monkeypatch,
):
    class _FixtureEmbedding:
        async def encode_single_full_async(self, _query):
            return {"dense": [1.0, 0.0, 0.0], "sparse": {}}

    collection = "governed_evidence_extras_fixture"
    tenant, corpus = "extras-tenant", "extras-corpus"
    source_id, evidence_id = str(uuid4()), str(uuid4())
    reviewer = str(uuid4())
    uri = f"https://example.invalid/synthetic/{source_id}"
    text = "Reflection reveals division without judgment."
    checksum = hashlib.sha256(text.encode()).hexdigest()

    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(settings, "canonical_evidence_collection", collection)
    monkeypatch.setattr(settings, "default_corpus_id", corpus)
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", False)

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as graph,
        TenantContext.scope(tenant),
    ):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        monkeypatch.setattr(
            dependencies,
            "get_container",
            lambda: SimpleNamespace(
                embedding=_FixtureEmbedding(),
                qdrant_client=qdrant,
                memgraph_driver=graph,
            ),
        )
        with graph.session() as session:
            session.run(PROJECTION_CONSTRAINT).consume()
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=3, distance=models.Distance.COSINE)
            },
        )
        # Register span intentionally WITHOUT a 'tags' field in p_spans (matching video/caption/editorial paths).
        release = (
            db.rpc(
                "register_evidence_source",
                {
                    "p_corpus_id": corpus,
                    "p_tenant_id": tenant,
                    "p_source_url": uri,
                    "p_source_identity": source_id,
                    "p_checksum": checksum,
                    "p_spans": [
                        {
                            "evidence_id": evidence_id,
                            "source_id": source_id,
                            "source_type": "video",
                            "canonical_uri": uri,
                            "source_version": "1",
                            "original_text": text,
                            "source_title": "Tagless canonical span",
                            "content_hash": checksum,
                            "start_time_ms": 1000,
                            "end_time_ms": 5000,
                        }
                    ],
                },
            )
            .execute()
            .data
        )
        db.table("evidence_speaker_reviews").insert(
            {
                "evidence_id": evidence_id,
                "teacher_id": "preethaji",
                "reviewer_id": reviewer,
                "evidence_ref": "fixture/speaker",
            }
        ).execute()
        db.table("evidence_graph_reviews").insert(
            {
                "evidence_id": evidence_id,
                "tenant_id": tenant,
                "reviewer_id": reviewer,
                "review_ref": "fixture/graph",
                "concept_id": "reflection",
                "concept_name": "Reflection",
                "review_status": "approved",
            }
        ).execute()
        db.rpc(
            "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
        ).execute()
        db.table("source_releases").update(
            {"rights_status": "licensed", "rights_basis_ref": "fixture/rights"}
        ).eq("id", release).execute()
        db.rpc("activate_source_release", {"p_release_id": release}).execute()

        store = EvidenceGovernanceStore(db)
        q_writer = GovernedQdrantProjection(db, qdrant, collection, lambda _t: [1.0, 0.0, 0.0])
        m_writer = GovernedMemgraphProjection(db, graph)
        while store.dispatch_one("qdrant", q_writer.apply):
            pass
        while store.dispatch_one("memgraph", m_writer.apply):
            pass

        # 1. With Qdrant unavailable, real Memgraph + Postgres governance still hydrates active evidence.
        down_qdrant = SimpleNamespace(
            search=lambda **_kw: (_ for _ in ()).throw(ConnectionError("down"))
        )
        degraded_harness = UnifiedEvidenceHarness(
            qdrant_adapter=down_qdrant,
            memgraph_adapter=MemgraphEvidenceAdapter(graph, tenant_id=tenant),
            resolve_candidates=lambda ids: store.resolve(ids, tenant_id=tenant, corpus_id=corpus),
            config=HarnessConfig(store_timeout_s=5.0),
        )
        degraded_pkg = degraded_harness.retrieve_and_verify(
            query="Reflection", query_dense=[1.0, 0.0, 0.0], research_mode=True
        )
        assert degraded_pkg.status == "answered"
        assert [ev.evidence_id for ev in degraded_pkg.evidence_items] == [evidence_id]
        assert degraded_pkg.evidence_items[0].text == text
        assert "qdrant:ConnectionError" in degraded_pkg.degraded_stores

        # 2. Real retrieve_documents through chat_evidence.retrieve_teaching_documents should NOT drop
        #    a licensed canonical span merely because p_spans omitted 'tags'.
        found = await retrieve_documents(
            {"question": "What does Reflection reveal?", "tenant_id": tenant, "corpus_id": corpus}
        )
        assert [doc["evidence_id"] for doc in found["documents"]] == [evidence_id]
