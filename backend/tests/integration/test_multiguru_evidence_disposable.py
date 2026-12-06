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
from services import chat_evidence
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
from services.first_person_context_store import (
    FirstPersonContextStore,
    FirstPersonContextStoreError,
    parent_point_id,
    point_id_for_record,
)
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
from tests.test_first_person_context_store import parent as fp_parent
from tests.test_first_person_context_store import span as fp_span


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
            tenant_scoped_teachers: bool = False,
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
                    tenant_scoped_teachers=tenant_scoped_teachers,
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

        # Review follow-up (HarnessConfig.tenant_scoped_teachers=True): the path chat uses for a
        # non-default tenant. No teacher allow-list at all, so isolation rests on tenant+corpus
        # alone. A tenant gets its own licensed span, sees no other tenant's span, and an
        # explicit both/all scope still abstains instead of widening.
        scoped_c = make_harness(other_tenant, other_corpus, tenant_scoped_teachers=True)
        own = scoped_c.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope=None, research_mode=True
        )
        assert own.status == "answered"
        assert {item.evidence_id for item in own.evidence_items} == {
            item.evidence_id for item in outsider_records
        }
        assert {item.teacher_id for item in own.evidence_items} == {guru_c}
        assert not (expected & {item.evidence_id for item in own.evidence_items})
        assert all(item.rights_status == "licensed" for item in own.evidence_items)
        for wildcard in ("both", "all"):
            widened = scoped_c.retrieve_and_verify(
                query="Reflection", query_dense=dense, teacher_scope=wildcard, research_mode=True
            )
            assert widened.status == "abstained"
            assert widened.abstain_reason == "ambiguous_teacher_scope"
            assert widened.evidence_items == []
        # Naming a teacher that only exists in the other tenant yields nothing from that tenant.
        foreign_named = scoped_c.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope=guru_a, research_mode=True
        )
        assert not (expected & {item.evidence_id for item in foreign_named.evidence_items})
        # And the default tenant's own harness never sees tenant C's span either.
        scoped_a = make_harness(tenant, corpus, tenant_scoped_teachers=True)
        mine = scoped_a.retrieve_and_verify(
            query="Reflection", query_dense=dense, teacher_scope=None, research_mode=True
        )
        assert {item.evidence_id for item in mine.evidence_items} == expected
        assert not (
            {item.evidence_id for item in outsider_records}
            & {i.evidence_id for i in mine.evidence_items}
        )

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

        # ADR G14 / OPEN-ENG-35: the legacy (evidence_id-less) chat path goes through the same
        # withdrawal / rights / tenant fence, against REAL Postgres (PostgREST) release rows.
        default_tenant = settings.default_tenant_id
        default_corpus = settings.default_corpus_id
        monkeypatch.setattr("app.telemetry_db._get_client", lambda: db)
        # Test 8 above pointed canonical_evidence_collection at the governed fixture, which turns
        # full canonical enforcement ON. The legacy fence under test is the path that applies
        # while it is OFF, so restore the default (unset) for this block.
        monkeypatch.setattr(settings, "canonical_evidence_collection", "")
        TenantContext.clear()

        def watch(video: str) -> str:
            return f"https://www.youtube.com/watch?v={video}"

        def legacy_clip(video: str) -> dict:
            return {"video_id": video, "verbatim_text": "legacy fixture span", "start_ms": 0}

        def served(*videos: str) -> list[str]:
            return [
                c["video_id"]
                for c in chat_evidence.filter_current_verbatim_clips_sync(
                    [legacy_clip(v) for v in videos], raise_on_unavailable=True
                )
            ]

        vids = {
            name: f"legacy-{name}-{uuid4().hex[:6]}" for name in ("live", "withdrawn", "revoked")
        }
        legacy_releases = {}
        for name, vid in vids.items():
            legacy_releases[name], _ = register_source(
                tenant_id=default_tenant,
                corpus_id=default_corpus,
                # The default tenant's registry holds the individual P&K teachers, not fixtures.
                guru_id="krishnaji",
                uri=watch(vid),
                passages=[("reflection", f"Legacy fixture passage {name}")],
            )
        never_released = f"legacy-unregistered-{uuid4().hex[:6]}"
        assert served(vids["live"], vids["withdrawn"], vids["revoked"], never_released) == [
            vids["live"],
            vids["withdrawn"],
            vids["revoked"],
            never_released,
        ]
        store.withdraw(legacy_releases["withdrawn"], "legacy fence drill: withdrawal")
        db.table("source_releases").update({"rights_status": "revoked"}).eq(
            "id", legacy_releases["revoked"]
        ).execute()
        # Withdrawn and un-licensed sources are never served; live and never-released
        # (legacy freeze, ADR 4.5) still are.
        assert served(vids["live"], vids["withdrawn"], vids["revoked"], never_released) == [
            vids["live"],
            never_released,
        ]
        # A cached exact-hit citation is judged by the same fence.
        assert (
            asyncio.run(chat_evidence.citations_verdict([legacy_clip(vids["withdrawn"])]))
            == chat_evidence.STALE_OR_WITHDRAWN
        )
        assert (
            asyncio.run(chat_evidence.citations_verdict([legacy_clip(vids["live"])]))
            == chat_evidence.CURRENT
        )
        # I7: another tenant withdrawing ITS release of a source never blocks the default tenant.
        foreign_vid = f"legacy-foreign-{uuid4().hex[:6]}"
        foreign_release, _ = register_source(
            tenant_id=other_tenant,
            corpus_id=default_corpus,
            guru_id=guru_c,
            uri=watch(foreign_vid),
            passages=[("reflection", "Foreign tenant legacy-url passage")],
        )
        store.withdraw(foreign_release, "legacy fence drill: foreign withdrawal")
        assert served(foreign_vid) == [foreign_vid]
        # A non-default tenant cannot read default-tenant legacy clips at all.
        with TenantContext.scope(other_tenant):
            assert (
                chat_evidence.filter_current_verbatim_clips_sync([legacy_clip(vids["live"])]) == []
            )
        # A real transport failure fails closed and is labelled, never "no clip".
        with SyncPostgrestClient("http://registry-unreachable.invalid:3000") as dead:
            monkeypatch.setattr("app.telemetry_db._get_client", lambda: dead)
            assert (
                chat_evidence.filter_current_verbatim_clips_sync([legacy_clip(vids["live"])]) == []
            )
            with pytest.raises(chat_evidence.CanonicalRegistryUnavailable):
                chat_evidence.filter_current_verbatim_clips_sync(
                    [legacy_clip(vids["live"])], raise_on_unavailable=True
                )
        monkeypatch.setattr("app.telemetry_db._get_client", lambda: db)

        # ADR G8 / OPEN-ENG-29: first-person spans carry source_id + tenant_id + corpus_id and are
        # read only inside exactly that scope (real Qdrant, non-frozen collection).
        fp_coll = f"fp_scope_fixture_{uuid4().hex[:8]}"
        qdrant.create_collection(
            fp_coll,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=len(dense), distance=models.Distance.COSINE
                )
            },
            sparse_vectors_config={"passage_sparse": models.SparseVectorParams()},
        )
        fixture_rights = {}
        import services.qdrant.indexer as _indexer

        real_rights = _indexer.resolve_source_rights_status
        # Fixture-only stand-in for the curated P&K rights register: the synthetic videos are
        # licensed, everything else still resolves through the real register. (The store, not
        # this stub, is what is under test.)
        monkeypatch.setattr(
            _indexer,
            "resolve_source_rights_status",
            lambda source_url=None, video_id=None, *a, **k: (
                "licensed"
                if video_id in fixture_rights
                else real_rights(source_url, video_id, *a, **k)
            ),
        )

        def write_scoped(store_obj, name, scope_tenant, scope_corpus, *, scoped=True):
            video = f"fpscope{name}"
            fixture_rights[video] = True
            url = watch(video)
            extra = (
                {
                    "tenant_id": scope_tenant,
                    "corpus_id": scope_corpus,
                    "source_id": make_source_id(url),
                }
                if scoped
                # The shared fp_span fixture defaults to the default scope, so an unscoped
                # span has to null the three fields explicitly.
                else {"tenant_id": None, "corpus_id": None, "source_id": None}
            )
            sp = fp_span(
                0,
                video_id=video,
                source_url=url,
                parent_unit_id=f"parent-{name}",
                verbatim_text=f"Scoped first-person fixture passage {name}.",
                **extra,
            )
            store_obj.upsert(
                fp_parent([sp], parent_unit_id=f"parent-{name}"),
                [sp],
                vectors={sp.source_span_id: {"passage_dense": dense}},
            )
            return sp.source_span_id

        def fp_store(t, c):
            return FirstPersonContextStore(qdrant, fp_coll, tenant_id=t, corpus_id=c)

        span_a = write_scoped(fp_store(tenant, corpus), "A", tenant, corpus)
        span_b = write_scoped(fp_store(other_tenant, other_corpus), "B", other_tenant, other_corpus)
        span_d = write_scoped(
            fp_store(default_tenant, default_corpus), "D", default_tenant, default_corpus
        )

        def read(t, c):
            return {
                s.source_span_id
                for ctx in fp_store(t, c).retrieve(dense, guru_id=None)
                for s in ctx.spans
            }

        # Positive hit for every tenant, and no tenant sees another's span (both directions,
        # including default <-> non-default).
        assert read(tenant, corpus) == {span_a}
        assert read(other_tenant, other_corpus) == {span_b}
        assert read(default_tenant, default_corpus) == {span_d}
        # Right tenant, wrong corpus reads nothing.
        assert read(tenant, other_corpus) == set()
        # A scope-less span cannot be written here, and an unscoped read raises.
        with pytest.raises(FirstPersonContextStoreError, match="requires tenant_id"):
            write_scoped(fp_store(tenant, corpus), "U", tenant, corpus, scoped=False)
        TenantContext.clear()
        with pytest.raises(ValueError, match="explicit tenant_id and corpus_id"):
            FirstPersonContextStore(qdrant, fp_coll).retrieve(dense, guru_id=None)
        # Defence in depth: a payload written around the store with no scope is never served.
        stray_video = "fpscopeSTRAY"
        fixture_rights[stray_video] = True
        stray = fp_span(
            0,
            video_id=stray_video,
            source_url=watch(stray_video),
            parent_unit_id="parent-stray",
            verbatim_text="Unscoped stray passage written around the store.",
            tenant_id=None,
            corpus_id=None,
            source_id=None,
        )
        stray_parent = fp_parent([stray], parent_unit_id="parent-stray")
        qdrant.upsert(
            collection_name=fp_coll,
            points=[
                models.PointStruct(
                    id=point_id,
                    vector=vec,
                    payload=payload,
                )
                for point_id, vec, payload in (
                    (
                        point_id_for_record(stray.source_span_id),
                        {"passage_dense": dense},
                        {**stray.to_payload(), "domain_rights_status": "licensed"},
                    ),
                    (parent_point_id("parent-stray"), {}, stray_parent.to_payload()),
                )
            ],
            wait=True,
        )
        assert read(tenant, corpus) == {span_a}
        assert read(default_tenant, default_corpus) == {span_d}
        qdrant.delete_collection(fp_coll)

        # Frozen-contract collection holding REAL-shaped legacy points: the payload is exactly
        # SourceSpan.to_payload() of an unscoped span (what v13 points are), i.e. the
        # tenant_id/corpus_id/source_id KEYS ARE ABSENT. The "empty OR default" read filter must
        # match them (IsEmptyCondition is true for an absent key; MatchValue("") would not).
        frozen_coll = f"first_person_scope_fixture_{uuid4().hex[:8]}"
        qdrant.create_collection(
            frozen_coll,
            vectors_config={
                "passage_dense": models.VectorParams(
                    size=len(dense), distance=models.Distance.COSINE
                )
            },
            sparse_vectors_config={"passage_sparse": models.SparseVectorParams()},
        )
        legacy_store = FirstPersonContextStore(qdrant, frozen_coll)
        assert legacy_store._is_frozen_legacy_pnk_collection()
        legacy_vectors = {"L1": [1.0, 0.0, 0.0], "L2": [0.9, 0.3, 0.0], "L3": [0.4, 0.9, 0.0]}
        legacy_ids = {}
        for name, vec in legacy_vectors.items():
            video = f"fpfrozen{name}"
            fixture_rights[video] = True
            sp = fp_span(
                0,
                video_id=video,
                source_url=watch(video),
                parent_unit_id=f"parent-{name}",
                verbatim_text=f"Legacy-shaped first-person passage {name}.",
                tenant_id=None,
                corpus_id=None,
                source_id=None,
            )
            legacy_store.upsert(
                fp_parent([sp], parent_unit_id=f"parent-{name}"),
                [sp],
                vectors={sp.source_span_id: {"passage_dense": vec}},
            )
            legacy_ids[name] = sp.source_span_id
        stored, _ = qdrant.scroll(frozen_coll, limit=20, with_payload=True)
        assert len(stored) == 2 * len(legacy_vectors)  # child + parent per passage
        assert all(
            not {"tenant_id", "corpus_id", "source_id"} & set(point.payload) for point in stored
        )
        # Baseline order straight from Qdrant with NO scope filter at all.
        raw = qdrant.query_points(
            frozen_coll,
            query=[1.0, 0.0, 0.0],
            using="passage_dense",
            query_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="record_type", match=models.MatchValue(value="retrieval_child")
                    )
                ]
            ),
            limit=10,
            with_payload=True,
        ).points
        baseline = [point.payload["source_span_id"] for point in raw]
        assert baseline == [legacy_ids[n] for n in ("L1", "L2", "L3")]
        TenantContext.clear()
        served_legacy = [
            s_.source_span_id
            for ctx in legacy_store.retrieve([1.0, 0.0, 0.0], guru_id=None)
            for s_ in ctx.spans
        ]
        assert served_legacy == baseline  # same ids, same order, scope-less points matched
        # Explicit default scope (what chat passes for the default tenant) reads the same.
        explicit = FirstPersonContextStore(
            qdrant, frozen_coll, tenant_id=default_tenant, corpus_id=default_corpus
        )
        assert [
            s_.source_span_id
            for ctx in explicit.retrieve([1.0, 0.0, 0.0], guru_id=None)
            for s_ in ctx.spans
        ] == baseline
        # A non-default tenant gets none: constructing for it is refused, and a per-call or
        # ambient tenant override on the default store is refused too.
        with pytest.raises(ValueError, match="Frozen P&K collection"):
            FirstPersonContextStore(qdrant, frozen_coll, tenant_id=other_tenant)
        with pytest.raises(ValueError, match="Frozen P&K collection"):
            legacy_store.retrieve([1.0, 0.0, 0.0], guru_id=None, tenant_id=other_tenant)
        with TenantContext.scope(other_tenant), pytest.raises(ValueError, match="Frozen P&K"):
            legacy_store.retrieve([1.0, 0.0, 0.0], guru_id=None)
        qdrant.delete_collection(frozen_coll)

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
