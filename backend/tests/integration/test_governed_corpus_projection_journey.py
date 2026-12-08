"""Run authenticated corpus intake and the real worker on isolated projection stores."""

from __future__ import annotations

import dataclasses
import importlib
import json
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app import dependencies, telemetry_db
from app.config import settings
from domain.evidence_contract import ClaimEvidenceMapping, EpistemicCategory
from evaluation.governed_retrieval import evaluate_candidates
from ingest.pipeline import IngestionPipeline
from services import embedding_service
from services.evidence_adapters.memgraph_adapter import MemgraphEvidenceAdapter
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)
from services.evidence_adapters.okf_projection import GovernedOKFEvidenceAdapter
from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_governance import EvidenceGovernanceStore
from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness
from tasks.evidence_outbox_tasks import drain_evidence_outbox


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("CORPUS_DISPOSABLE_EVIDENCE") != "1",
    reason="Requires the private evidence Compose project",
)
async def test_ingest_review_project_correct_and_withdraw(monkeypatch, tmp_path):
    # Fixture teachers are deliberately not the registered P&K teachers: the registry binds
    # preethaji/krishnaji to the default tenant, so using them here would be a cross-tenant
    # attribution that the speaker-review trigger now (correctly) refuses.
    tenant, corpus = "corpus-journey-tenant", "corpus-journey"
    source_url = "https://example.invalid/synthetic/reflection"
    collection = "governed_evidence_corpus_journey"
    reviewer = str(uuid4())
    original = "  A quiet reflection begins with attention.\n"
    corrected = "  Reflection can begin by listening with attention.\n"
    use_local_model = os.getenv("CORPUS_REAL_EMBEDDINGS") == "1"
    run_evaluator = use_local_model or os.getenv("CORPUS_FINGERPRINT_EVAL") == "1"
    encoder = embedding_service.get_embedding_service() if use_local_model else None
    embedding = encoder.encode_single("Reflection") if encoder else [1.0, 0.0, 0.0]
    if use_local_model:
        assert len(embedding) == settings.embedding_dimension

    for name, value in {
        "canonical_evidence_collection": collection,
        "canonical_evidence_document_intake_enabled": True,
        "canonical_evidence_okf_projection_enabled": True,
        "canonical_evidence_memgraph_projection_enabled": True,
    }.items():
        monkeypatch.setattr(settings, name, value)

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as graph,
    ):
        assert not db.table("source_releases").select("id").eq("corpus_id", corpus).execute().data
        projection = GovernedMemgraphProjection(db, graph)
        with pytest.raises(RuntimeError, match="uniqueness constraint is required"):
            projection.verify_target()
        with graph.session() as session:
            session.run(PROJECTION_CONSTRAINT).consume()
        projection.verify_target()
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=len(embedding), distance=models.Distance.COSINE
                )
            },
        )

        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        monkeypatch.setattr(
            dependencies,
            "get_container",
            lambda: SimpleNamespace(qdrant_client=qdrant, memgraph_driver=graph),
        )

        embedded = []

        def encode(text):
            embedded.append(text)
            return encoder.encode_single(text) if encoder else embedding

        monkeypatch.setattr(
            embedding_service,
            "get_embedding_service",
            lambda: SimpleNamespace(encode_single=encode),
        )

        # Canonical raw ingestion should be usable with just the registry, without touching the
        # legacy Redis, embedding, Qdrant, generated OKF, or ontology-extraction clients.
        pipeline = object.__new__(IngestionPipeline)
        pipeline._corpus_id = corpus

        async def ingest(text, *, url=source_url, tenant_id=tenant):
            result = await pipeline.ingest_raw_text(
                text=text,
                source_url=url,
                title="Synthetic reflection",
                content_type="document",
                tenant_id=tenant_id,
                tags=["Reflection"],
            )
            assert result["status"] == "success"
            assert result["publication_state"] == "pending_review"
            assert result["chunks_indexed"] == 0
            release = result["release_id"]
            [record] = (
                db.table("canonical_evidence")
                .select("evidence_id,original_text")
                .eq("release_id", release)
                .execute()
                .data
            )
            assert record["original_text"] == text
            return release, record["evidence_id"]

        def approve(release, *, actor=reviewer):
            db.rpc(
                "approve_source_release", {"p_release_id": release, "p_approved_by": actor}
            ).execute()
            db.table("source_releases").update(
                {"rights_status": "licensed", "rights_basis_ref": "fixture/rights"}
            ).eq("id", release).execute()
            db.rpc("activate_source_release", {"p_release_id": release}).execute()

        def review(evidence_id, *, tenant_id=tenant, actor=reviewer, teacher_id=None):
            current = {"evidence_id": evidence_id, "tenant_id": tenant_id, "reviewer_id": actor}
            if run_evaluator or teacher_id:
                db.table("evidence_speaker_reviews").insert(
                    {
                        "evidence_id": evidence_id,
                        "reviewer_id": actor,
                        "teacher_id": teacher_id or "journey_alpha_guru",
                        "evidence_ref": "synthetic fixture attribution",
                    }
                ).execute()
            db.table("evidence_graph_reviews").insert(
                {
                    **current,
                    "review_ref": "fixture/graph-review",
                    "concept_id": "reflection",
                    "concept_name": "Reflection",
                    "review_status": "approved",
                }
            ).execute()
            db.table("evidence_okf_reviews").insert(
                [
                    {
                        **current,
                        "review_ref": "fixture/okf-review",
                        "title": "Reflection",
                        "body": "An approved interpretation.",
                        "concepts": ["reflection"],
                        "review_status": "approved",
                    },
                    {
                        **current,
                        "review_ref": "fixture/okf-rejected",
                        "title": "Reflection",
                        "body": "A rejected draft.",
                        "concepts": ["reflection"],
                        "review_status": "rejected",
                    },
                ]
            ).execute()

        def drain():
            for _ in range(10):
                if not any(drain_evidence_outbox.run().values()):
                    return
            pytest.fail("Canonical delivery queue did not drain")

        store = EvidenceGovernanceStore(db)

        def resolve(ids):
            return store.resolve(ids, tenant_id=tenant, corpus_id=corpus)

        vector = QdrantEvidenceAdapter(qdrant, collection, tenant_id=tenant, corpus_id=corpus)
        concepts = MemgraphEvidenceAdapter(graph, tenant_id=tenant)
        okf = GovernedOKFEvidenceAdapter(db, tenant_id=tenant, corpus_id=corpus)
        journey_config = HarnessConfig(
            store_timeout_s=10, allow_unattributed=True, tenant_scoped_teachers=True
        )
        harness = UnifiedEvidenceHarness(
            qdrant_adapter=vector,
            memgraph_adapter=concepts,
            okf_adapter=okf,
            # This journey ingests a teacher-less document; M4 (G13) makes the harness refuse
            # unattributed evidence unless a caller opts in, and an unscoped query is bounded to
            # the P&K registry unless the tenant opts out (tenant_scoped_teachers): this fixture
            # is a non-P&K tenant, so it sets both explicitly.
            config=journey_config,
            resolve_candidates=resolve,
        )

        def discover():
            return harness.retrieve_and_verify(
                query="Reflection", query_dense=embedding, research_mode=True
            ).evidence_items

        first_release, first_id = await ingest(original)
        assert (first_release, first_id) == await ingest(original)
        drain()
        assert not discover()

        approve(first_release)
        review(first_id)
        drain()
        assert [hit.evidence_id for hit in vector.search(query_dense=embedding)] == [first_id]
        assert [hit.evidence_id for hit in concepts.discover_by_concepts(["Reflection"])] == [
            first_id
        ]
        [note] = okf.search(query_dense=embedding, raise_on_error=True)
        assert note.evidence_id == first_id and note.text == ""
        assert not any("A rejected draft." in text for text in embedded)
        assert not GovernedOKFEvidenceAdapter(db, tenant_id="outside", corpus_id=corpus).search(
            query_dense=embedding, raise_on_error=True
        )
        assert [hit.text for hit in discover()] == [original]
        # No Bolt listener exists on loopback in this test container. Keep the
        # actual adapter and driver so the real transport failure is exercised.
        with GraphDatabase.driver("bolt://127.0.0.1:7687", connection_timeout=1) as offline_graph:
            degraded_harness = UnifiedEvidenceHarness(
                qdrant_adapter=vector,
                memgraph_adapter=MemgraphEvidenceAdapter(offline_graph, tenant_id=tenant),
                okf_adapter=okf,
                config=dataclasses.replace(journey_config, store_timeout_s=5),
                resolve_candidates=resolve,
            )
            degraded = degraded_harness.retrieve_and_verify(
                query="Reflection", query_dense=embedding, research_mode=True
            )
        assert [item.evidence_id for item in degraded.evidence_items] == [first_id]
        assert any(failure.startswith("memgraph:") for failure in degraded.degraded_stores)
        assert not harness.retrieve_and_verify(
            query="Reflection", query_dense=embedding, research_mode=True
        ).degraded_stores
        baseline = {"id": "reflection", "query": "Reflection", "expected_status": "answered"}
        report = evaluate_candidates([baseline], lambda _: embedding, harness, research_mode=True)
        assert report["mechanical_passed"], report["mechanical_failures"]
        assert report["candidate_cases_for_human_review"][0]["top_evidence_id"] == first_id
        if run_evaluator:
            ops = Path(__file__).resolve().parents[3] / "scripts" / "ops"
            monkeypatch.syspath_prepend(str(ops))
            runner = importlib.import_module("run_governed_retrieval_eval")
            # The synthetic tenant deliberately uses unattributed documents. Keep the
            # evaluator's rights and speaker gates while declaring this fixture's scope.
            monkeypatch.setattr(
                "services.unified_evidence_harness.HarnessConfig",
                lambda **kwargs: HarnessConfig(
                    **kwargs, allow_unattributed=True, tenant_scoped_teachers=True
                ),
            )
            dataset = tmp_path / "governed-cases.jsonl"
            dataset.write_text(json.dumps(baseline) + "\n", encoding="utf-8")
            receipt_path = tmp_path / "shadow-build.json"
            receipt = {
                "status": "shadow_built_and_verified",
                "tenant_id": tenant,
                "corpus_id": corpus,
                "collection_fingerprint": runner.collection_fingerprint(
                    qdrant, collection, tenant, corpus
                ),
            }
            args = SimpleNamespace(
                dataset=dataset,
                collection=collection,
                tenant=tenant,
                corpus=corpus,
                qdrant_url="http://qdrant:6333",
                memgraph_url="bolt://memgraph:7687",
                ablation=True,
                shadow_build_report=receipt_path,
            )
            receipt_path.write_text(json.dumps({**receipt, "tenant_id": "other"}))
            with pytest.raises(ValueError, match="differs from the verified shadow build"):
                runner.run(args)
            receipt_path.write_text(json.dumps(receipt))
            # Competing same-tenant corpus hits sort before the fixture and exceed
            # the graph limit. A tenant-only adapter can starve the correct corpus.
            with graph.session() as session:
                session.run(
                    """
                    UNWIND range(1, 15) AS i
                    CREATE (c:Concept {name: 'Reflection', tenant_id: $tenant,
                        corpus_id: 'other-corpus', rights_status: 'licensed',
                        review_status: 'approved', release_status: 'active',
                        source_id: 'other', source_version: '1', source_hash: 'hash'})
                    CREATE (u:TUTeachingUnit {evidence_id: '000-other-' + toString(i),
                        tenant_id: $tenant, corpus_id: 'other-corpus', rights_status: 'licensed',
                        review_status: 'approved', release_status: 'active',
                        source_id: 'other', source_version: '1', source_hash: 'hash'})
                    CREATE (c)-[:TU_HAS_CONCEPT {tenant_id: $tenant, corpus_id: 'other-corpus',
                        rights_status: 'licensed', review_status: 'approved', release_status: 'active',
                        source_id: 'other', source_version: '1', source_hash: 'hash',
                        provenance_kind: 'fixture'}]->(u)
                    """,
                    tenant=tenant,
                ).consume()
            unscoped_hits = MemgraphEvidenceAdapter(graph, tenant_id=tenant).discover_by_concepts(
                ["Reflection"], limit=10, raise_on_error=True
            )
            assert (
                len([hit for hit in unscoped_hits if hit.evidence_id.startswith("000-other-")])
                == 10
            )
            recorded = []
            original_discover = MemgraphEvidenceAdapter.discover_by_concepts

            def capture_discovery(adapter, *values, **options):
                hits = original_discover(adapter, *values, **options)
                recorded.append(
                    (adapter._tenant_id, adapter._corpus_id, [hit.evidence_id for hit in hits])
                )
                return hits

            with monkeypatch.context() as scoped:
                scoped.setattr(settings, "multitenancy_guard_mode", "enforce")
                scoped.setattr(MemgraphEvidenceAdapter, "discover_by_concepts", capture_discovery)
                run = runner.run(args)
            assert recorded
            assert all(t == tenant and c == corpus for t, c, _ in recorded)
            assert all(
                not any(eid.startswith("000-other-") for eid in hits) for _, _, hits in recorded
            )
            with graph.session() as session:
                session.run(
                    "MATCH (n {tenant_id: $tenant, corpus_id: 'other-corpus'}) DETACH DELETE n",
                    tenant=tenant,
                ).consume()
            assert run["mechanical_passed"], run["mechanical_failures"]
            assert run["candidate_cases_for_human_review"][0]["top_evidence_id"] == first_id
            assert len(run["corpus_fingerprint"]["points_sha256"]) == 64
            ablation_summary = run["graph_ablation"]["summary"]
            assert ablation_summary["total_cases"] == 1
            assert ablation_summary["combined_mechanical_passed"] is True
            assert ablation_summary["combined_answered"] == 1
            ablation = run["graph_ablation"]
            assert set(ablation["arm_reports"]) == {
                "vector_only",
                "vector_graph",
                "vector_okf",
                "combined",
            }
            assert all(arm["mechanical_passed"] for arm in ablation["arm_reports"].values())
            assert all(
                pair["comparable_cases"] == 1 for pair in ablation["arm_comparisons"].values()
            )
            assert all(len(arm["observations"]) == 1 for arm in ablation["arm_reports"].values())
            if use_local_model:
                assert run["scope"]["embedding"]["revision"]
            packet = tmp_path / "review-packet"
            runner.build_packet(run, packet)
            assert (packet / "decisions.csv").is_file()

        second_release, second_id = await ingest(corrected)
        assert second_release != first_release and second_id != first_id
        assert [hit.text for hit in discover()] == [original]
        approve(second_release)
        assert not discover()
        review(second_id)
        drain()
        [current] = discover()
        assert current.evidence_id == second_id and current.text == corrected
        assert store.get_original(first_id)["original_text"] == original

        store.withdraw(second_release, "fixture withdrawal")
        assert not discover()
        report = evaluate_candidates(
            [{**baseline, "expected_status": "abstained"}],
            lambda _: embedding,
            harness,
            research_mode=True,
        )
        assert report["mechanical_passed"], report["mechanical_failures"]
        assert report["candidate_cases_for_human_review"][0]["top_evidence_id"] == ""
        drain()
        assert not vector.search(query_dense=embedding, raise_on_error=True)
        assert not concepts.discover_by_concepts(["Reflection"], raise_on_error=True)
        assert not okf.search(query_dense=embedding, raise_on_error=True)

        # Separate registrations share a topic, collection and deterministic vector.
        # Three belong to the requested tenant and are approved by different fixture actors.
        # The foreign release is also active, while the last is still under review.
        alpha_text = "Reflection begins with quiet attention."
        beta_text = "During reflection, listen with attention."
        gamma_text = "Cultivate quiet attention during reflection."
        alpha_release, alpha_id = await ingest(alpha_text, url=f"{source_url}/alpha")
        beta_release, beta_id = await ingest(beta_text, url=f"{source_url}/beta")
        gamma_release, gamma_id = await ingest(gamma_text, url=f"{source_url}/gamma")
        outside_tenant = "corpus-journey-outside"
        outside_release, outside_id = await ingest(
            "Quiet attention in reflection is the starting point.",
            url=f"{source_url}/outside",
            tenant_id=outside_tenant,
        )
        _, pending_id = await ingest(
            "Pay close attention during reflection.", url=f"{source_url}/pending"
        )
        other_reviewer = str(uuid4())
        approve(alpha_release)
        review(alpha_id, teacher_id="journey_alpha_guru")
        approve(beta_release, actor=other_reviewer)
        review(beta_id, actor=other_reviewer, teacher_id="journey_beta_guru")
        approve(gamma_release, actor=other_reviewer)
        review(gamma_id, actor=other_reviewer, teacher_id="journey_alpha_guru")
        approve(outside_release, actor=other_reviewer)
        review(
            outside_id,
            tenant_id=outside_tenant,
            actor=other_reviewer,
            teacher_id="journey_alpha_guru",
        )
        drain()

        assert set(resolve([alpha_id, beta_id, gamma_id, outside_id, pending_id])) == {
            alpha_id,
            beta_id,
            gamma_id,
        }
        outside_vector = QdrantEvidenceAdapter(
            qdrant, collection, tenant_id=outside_tenant, corpus_id=corpus
        )
        assert [hit.evidence_id for hit in outside_vector.search(query_dense=embedding)] == [
            outside_id
        ]
        outside_graph = MemgraphEvidenceAdapter(graph, tenant_id=outside_tenant)
        assert [hit.evidence_id for hit in outside_graph.discover_by_concepts(["Reflection"])] == [
            outside_id
        ]
        outside_okf = GovernedOKFEvidenceAdapter(db, tenant_id=outside_tenant, corpus_id=corpus)
        assert [
            hit.evidence_id
            for hit in outside_okf.search(query_dense=embedding, raise_on_error=True)
        ] == [outside_id]

        claim = ClaimEvidenceMapping(
            claim_id="quote",
            claim_text="quiet attention",
            epistemic_category=EpistemicCategory.VERBATIM_EVIDENCE,
            teacher_attributed="journey_alpha_guru",
            evidence_ids=[alpha_id, alpha_id, beta_id, gamma_id],
        )
        all_sources = harness.retrieve_and_verify(
            query="Reflection",
            query_dense=embedding,
            research_mode=True,
            proposed_claims=[claim],
        )
        assert all_sources.status == "answered"
        assert all_sources.degraded_stores == []
        assert len(all_sources.evidence_items) == 3
        assert {item.evidence_id: item.text for item in all_sources.evidence_items} == {
            alpha_id: alpha_text,
            beta_id: beta_text,
            gamma_id: gamma_text,
        }
        sources = {item.evidence_id: item.source_id for item in all_sources.evidence_items}
        assert len(set(sources.values())) == 3
        for item in all_sources.evidence_items:
            assert {"qdrant", "memgraph", "okf"} <= set(item.retrieval_lanes)
        assert all_sources.claim_verification is not None
        assert all_sources.claim_verification.passed
        [mapping] = all_sources.claim_verification.mappings
        assert len(mapping.supporting_source_ids) == 2
        assert set(mapping.supporting_source_ids) == {sources[alpha_id], sources[gamma_id]}
        scoped = harness.retrieve_and_verify(
            query="Reflection",
            query_dense=embedding,
            teacher_scope="journey_beta_guru",
            research_mode=True,
        )
        assert [item.evidence_id for item in scoped.evidence_items] == [beta_id]

        store.withdraw(alpha_release, "fixture withdrawal of one contributor")
        # Projection delivery is intentionally delayed. Only the canonical check can deny the
        # stale hit here, while still returning the independent active release.
        assert alpha_id in {hit.evidence_id for hit in vector.search(query_dense=embedding)}
        assert {item.evidence_id for item in discover()} == {beta_id, gamma_id}
        stale_claim = harness.retrieve_and_verify(
            query="Reflection",
            query_dense=embedding,
            research_mode=True,
            proposed_claims=[claim],
        )
        assert stale_claim.status == "claim_rejected"
        assert stale_claim.claim_verification is not None
        assert stale_claim.claim_verification.mappings[0].supporting_source_ids == []
        drain()
        assert {hit.evidence_id for hit in vector.search(query_dense=embedding)} == {
            beta_id,
            gamma_id,
        }
        assert {hit.evidence_id for hit in concepts.discover_by_concepts(["Reflection"])} == {
            beta_id,
            gamma_id,
        }
        assert {hit.evidence_id for hit in okf.search(query_dense=embedding)} == {beta_id, gamma_id}
