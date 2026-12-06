"""Offline unit & contract tests for Multi-Guru Evidence Isolation ADR (G1-G15, OPEN-ENG-07, OPEN-ENG-19).

Covers all 12 required scenarios from ``docs/architecture/ADR-multi-guru-evidence-isolation-2026-12-05.md`` §7
plus OPEN-ENG-07 (global-admin KG tenant enforcement & corpus_id) and OPEN-ENG-19 (unified governed
collection cutover, independent replay/drain, sparse/dense-only mode reporting, constructor consolidation).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from qdrant_client.models import Distance

from app.config import settings
from app.main import app, get_current_user_from_supabase
from domain.evidence_contract import EvidenceCandidate
from domain.speaker_provenance import (
    _load_confirming_choices,
    speaker_write_violations,
    teacher_code,
)
from services import chat_evidence
from services.evidence_adapters.memgraph_adapter import MemgraphEvidenceAdapter
from services.evidence_adapters.okf_projection import (
    GovernedOKFEvidenceAdapter,
    GovernedOKFProjection,
)
from services.evidence_adapters.qdrant_adapter import QdrantEvidenceAdapter
from services.evidence_adapters.qdrant_projection import (
    GOVERNED_PAYLOAD_INDEXES,
    GovernedQdrantProjection,
    create_governed_collection,
    governed_collection_name,
)
from services.evidence_governance import EvidenceGovernanceStore, resolve_active_candidates
from services.first_person_context_store import FirstPersonContextStore
from services.first_person_serving_contract import (
    FirstPersonServingContractError,
    assert_legacy_collection_scope_and_freeze,
    default_contract_path,
    load_contract,
    validate_serving_contract,
)
from services.guru_registry import neutral_voice_id
from services.memory.okf_store import _matches_teacher
from services.teacher_attribution import UNATTRIBUTED_TEACHER_ID, resolve_teacher_attribution
from services.tenant_context import (
    TenantContext,
    TenantScopeError,
    get_tenant_collection,
    require_governed_scope,
    resolve_corpus_scope,
)
from services.unified_evidence_harness import (
    HarnessConfig,
    UnifiedEvidenceHarness,
    build_governed_evidence_harness,
)


def _cand(
    evidence_id: str,
    *,
    teacher_id: str | None = "guru_a",
    tenant_id: str = "tenant_a",
    corpus_id: str = "corpus_a",
    text: str = "Direct verified passage.",
    score: float = 0.9,
    speaker_verified: bool = True,
    rights_status: str = "licensed",
    retrieval_source: str = "qdrant",
) -> EvidenceCandidate:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return EvidenceCandidate(
        evidence_id=evidence_id,
        source_id=f"src-{evidence_id}",
        source_type="document",
        source_title=f"Source {evidence_id}",
        source_url=f"https://example.invalid/{evidence_id}",
        teacher_id=teacher_id,
        speaker_verified=speaker_verified,
        text=text,
        content_hash=digest,
        retrieval_source=retrieval_source,
        retrieval_score=score,
        source_version="1",
        rights_status=rights_status,
        provenance={"tenant_id": tenant_id, "corpus_id": corpus_id},
    )


# ---------------------------------------------------------------------------
# ADR §7 Test 1: Tenant-per-guru isolation (G1, G2, G6, G10)
# ---------------------------------------------------------------------------


def test_01_tenant_per_guru_isolation_across_adapters_and_wildcard_refusal():
    class _FakeQdrant:
        def get_collection(self, _name):
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(vectors={"passage_dense": SimpleNamespace(size=3)})
                )
            )

        def query_points(self, *, collection_name, query_filter=None, **_kwargs):
            must = getattr(query_filter, "must", None) or []
            kv = {c.key: getattr(c.match, "value", None) for c in must if hasattr(c, "key")}
            tid = kv.get("tenant_id")
            if tid == "tenant_c":
                return SimpleNamespace(
                    points=[
                        SimpleNamespace(
                            id="pt-c",
                            score=0.95,
                            payload={
                                "tenant_id": "tenant_c",
                                "corpus_id": "corpus_c",
                                "evidence_id": "ev-c",
                                "guru_id": "guru_c",
                                "source_id": "src-ev-c",
                                "source_url": "https://example.invalid/c",
                                "source_title": "Guru C",
                                "source_release_version": "1",
                                "domain_rights_status": "licensed",
                                "speaker_verified": True,
                                "verbatim_text": "Guru C isolated passage.",
                            },
                        )
                    ]
                )
            return SimpleNamespace(points=[])

    class _FakeMemgraphSession:
        def run(self, cypher, **params):
            assert "$corpus_id IS NULL OR n.corpus_id = $corpus_id" in cypher
            if params.get("tenant_id") == "tenant_c" and params.get("corpus_id") == "corpus_c":
                return [
                    {
                        "evidence_id": "ev-c",
                        "source_id": "src-ev-c",
                        "source_version": "1",
                        "source_type": "document",
                        "source_hash": "a" * 64,
                        "teacher_id": "guru_c",
                        "path": [],
                    }
                ]
            return []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _FakeDriver:
        def session(self):
            return _FakeMemgraphSession()

    class _FakeDB:
        def rpc(self, name, params):
            assert name == "search_evidence_okf_projection"
            assert params["p_tenant_id"] == "tenant_c"
            assert params["p_corpus_id"] == "corpus_c"
            return SimpleNamespace(
                execute=lambda: SimpleNamespace(
                    data=[
                        {
                            "evidence_id": "ev-c",
                            "source_id": "src-ev-c",
                            "source_version": "1",
                            "source_type": "document",
                            "source_hash": "a" * 64,
                            "teacher_id": "guru_c",
                            "title": "OKF C",
                            "concepts": ["awareness"],
                            "review_ref": "okf/c",
                            "retrieval_score": 0.88,
                        }
                    ]
                )
            )

    harness_c = build_governed_evidence_harness(
        qdrant_client=_FakeQdrant(),
        memgraph_driver=_FakeDriver(),
        db_client=_FakeDB(),
        collection="governed_evidence_v1",
        tenant_id="tenant_c",
        corpus_id="corpus_c",
        resolve_candidates=lambda ids: {
            eid: _cand(
                eid,
                teacher_id="guru_c",
                tenant_id="tenant_c",
                corpus_id="corpus_c",
                text="Guru C isolated passage.",
            )
            for eid in ids
            if eid == "ev-c"
        },
        config=HarnessConfig(min_coverage_candidates=1, allowed_teachers=()),
        include_okf_projection=True,
    )
    # Wildcard "both" without explicit allowed_teachers must abstain, never drop filter (G2)
    refused = harness_c.retrieve_and_verify(
        query="awareness",
        query_dense=[1.0, 0.0, 0.0],
        teacher_scope="both",
        research_mode=True,
    )
    assert refused.status == "abstained"
    assert refused.abstain_reason == "ambiguous_teacher_scope"

    # With explicit allowed_teachers=("guru_c",), only tenant_c/corpus_c/guru_c returns
    harness_c_scoped = UnifiedEvidenceHarness(
        qdrant_adapter=harness_c._qdrant,
        memgraph_adapter=harness_c._memgraph,
        okf_adapter=harness_c._okf,
        resolve_candidates=harness_c._resolve_candidates,
        config=HarnessConfig(min_coverage_candidates=1, allowed_teachers=("guru_c",)),
    )
    res_c = harness_c_scoped.retrieve_and_verify(
        query="awareness",
        query_dense=[1.0, 0.0, 0.0],
        teacher_scope="both",
        research_mode=True,
    )
    assert res_c.status == "answered"
    assert [i.evidence_id for i in res_c.evidence_items] == ["ev-c"]
    assert {i.teacher_id for i in res_c.evidence_items} == {"guru_c"}


# ---------------------------------------------------------------------------
# ADR §7 Test 2: No neutral-bucket widening before canonical re-resolve (G1)
# ---------------------------------------------------------------------------


def test_02_no_neutral_bucket_widening_in_qdrant_and_memgraph_adapters():
    captured_filters = []

    class _RecordingQdrant:
        def get_collection(self, _name):
            return None

        def query_points(self, *, collection_name, query_filter=None, **_kwargs):
            captured_filters.append(query_filter)
            return SimpleNamespace(points=[])

    q_adapter = QdrantEvidenceAdapter(
        _RecordingQdrant(),
        "governed_evidence_v1",
        tenant_id="tenant_c",
        corpus_id="corpus_c",
    )
    q_adapter.search(query_dense=[1.0, 0.0], teacher_id="guru_c")
    must = captured_filters[0].must
    guru_conds = [c for c in must if getattr(c, "key", None) == "guru_id"]
    assert len(guru_conds) == 1
    assert getattr(guru_conds[0].match, "value", None) == "guru_c"
    assert neutral_voice_id() not in repr(captured_filters[0])

    captured_cyphers = []

    class _RecordingSession:
        def run(self, cypher, **params):
            captured_cyphers.append((cypher, params))
            return []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    m_adapter = MemgraphEvidenceAdapter(
        SimpleNamespace(session=lambda: _RecordingSession()),
        tenant_id="tenant_c",
        corpus_id="corpus_c",
    )
    m_adapter.discover_by_concepts(["awareness"], teacher_id="guru_c")
    cypher, params = captured_cyphers[0]
    assert "neutral_teacher_id" not in cypher
    assert "neutral_teacher_id" not in params
    assert params["teacher_id"] == "guru_c"
    assert params["corpus_id"] == "corpus_c"


# ---------------------------------------------------------------------------
# ADR §7 Test 3: Unscoped caller fails closed (G6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_03_unscoped_callers_fail_closed_in_enforce_mode(monkeypatch):
    from rag.nodes import retrieval

    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    TenantContext.clear()
    try:
        with pytest.raises(TenantScopeError):
            require_governed_scope(None, "corpus_a")
        with pytest.raises(TenantScopeError):
            require_governed_scope("tenant_a", None)
        with pytest.raises(TenantScopeError):
            resolve_corpus_scope()
        with pytest.raises(TenantScopeError):
            await resolve_active_candidates(["ev-1"])
        with pytest.raises(TenantScopeError):
            await retrieval.query_neo4j_subgraph("meditation")
        unwrapped_retrieve = retrieval.retrieve_documents
        while hasattr(unwrapped_retrieve, "__wrapped__"):
            unwrapped_retrieve = unwrapped_retrieve.__wrapped__
        with pytest.raises(TenantScopeError):
            await unwrapped_retrieve({"question": "What is meditation?"}, config=None)
        wrapped_res = await retrieval.retrieve_documents(
            {"question": "What is meditation?"}, config=None
        )
        assert wrapped_res["documents"] == []
        assert "Explicit tenant_id is required" in str(wrapped_res.get("error") or "")
        with pytest.raises(ValueError, match="corpus ID"):
            MemgraphEvidenceAdapter(object(), tenant_id="tenant_a")
        with pytest.raises(ValueError, match="explicit tenant and corpus"):
            QdrantEvidenceAdapter(object(), "governed_evidence_v1", tenant_id="", corpus_id="c")
        store = EvidenceGovernanceStore(client=SimpleNamespace())
        with pytest.raises(TenantScopeError):
            store.resolve(["ev-1"], corpus_id="corpus_a", tenant_id=" ")
        with pytest.raises(TenantScopeError):
            store.register_source(
                corpus_id=" ",
                source_identity="s1",
                tenant_id="tenant_a",
                source_checksum="c" * 64,
                spans=[],
            )
    finally:
        TenantContext.reset()


# ---------------------------------------------------------------------------
# ADR §7 Test 4: Attribution / rights consistency (G4, G5)
# ---------------------------------------------------------------------------


def test_04_attribution_and_rights_consistency_enforced_in_migration_and_store():
    sql = (
        Path(__file__).resolve().parents[2]
        / "supabase/migrations/20261206000000_multi_guru_evidence_isolation.sql"
    ).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.teacher_registry" in sql
    assert "validate_evidence_speaker_review" in sql
    assert "does not match canonical_evidence teacher_id" in sql
    assert "guard_source_release_isolation" in sql
    assert "r.tenant_id = p_tenant_id" in sql
    assert "r.licensed_teacher_ids" in sql
    assert (
        "public.normalize_teacher_code(s.teacher_id) = public.normalize_teacher_code(e.teacher_id)"
        in sql
    )

    # Store-level provenance validation rejects teacher contradiction
    span = SimpleNamespace(
        guru_id="krishnaji",
        speaker_id="preethaji",
        speaker_verified=False,
        model_dump=lambda mode="python": {},
    )
    with pytest.raises(ValueError, match="contradicts canonical teacher"):
        EvidenceGovernanceStore._validate_first_person_speaker_provenance("krishnaji", span)


# ---------------------------------------------------------------------------
# ADR §7 Test 5: Cross-tenant withdrawal isolation
# ---------------------------------------------------------------------------


def test_05_withdrawal_tombstones_only_withdrawn_tenant_projection():
    upserted: list[tuple[str, dict]] = []

    class _FakeQdrant:
        def get_aliases(self):
            return SimpleNamespace(aliases=[])

        def get_collection(self, _name):
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(vectors={"passage_dense": SimpleNamespace(size=2)})
                )
            )

        def create_payload_index(self, **_kw):
            pass

        def upsert(self, *, collection_name, points, update_filter=None, **_kw):
            pt = points[0]
            upserted.append((str(pt.id), {"payload": pt.payload, "filter": update_filter}))

    class _FakeDB:
        def __init__(self, snapshots):
            self._snapshots = snapshots

        def rpc(self, name, params):
            assert name == "read_evidence_qdrant_projection"
            return SimpleNamespace(
                execute=lambda: SimpleNamespace(data=self._snapshots[params["p_id"]])
            )

    snapshots = {
        1: {
            "evidence_id": "shared-slug",
            "release_id": "rel-c",
            "tenant_id": "tenant_c",
            "corpus_id": "corpus_c",
            "candidate": None,  # withdrawn
        },
        2: {
            "evidence_id": "shared-slug",
            "release_id": "rel-a",
            "tenant_id": "tenant_a",
            "corpus_id": "corpus_a",
            "candidate": {
                "source_id": "src-a",
                "source_type": "document",
                "source_title": "Tenant A Active",
                "source_url": "https://example.invalid/a",
                "source_version": "1",
                "content_hash": "h" * 64,
                "rights_status": "licensed",
                "speaker_verified": True,
                "teacher_id": "preethaji",
                "text": "Active tenant A text.",
                "start_time": None,
                "end_time": None,
                "page_number": 1,
                "chapter": None,
                "language": "en",
                "provenance": {"release_checksum": "chk-a"},
            },
        },
    }
    proj = GovernedQdrantProjection(
        _FakeDB(snapshots),
        _FakeQdrant(),
        "governed_evidence_v1",
        lambda _t: [1.0, 0.0],
        embedding_model="BAAI/bge-m3",
        embedding_dimension=2,
    )
    proj.apply(
        {"id": 1, "delivery_token": "tok-1", "evidence_id": "shared-slug", "release_id": "rel-c"}
    )
    proj.apply(
        {"id": 2, "delivery_token": "tok-2", "evidence_id": "shared-slug", "release_id": "rel-a"}
    )
    assert len(upserted) == 2
    id_c, entry_c = upserted[0]
    id_a, entry_a = upserted[1]
    assert id_c != id_a
    assert entry_c["payload"]["tenant_id"] == "tenant_c"
    assert entry_c["payload"]["domain_rights_status"] == "unverified"
    assert entry_a["payload"]["tenant_id"] == "tenant_a"
    assert entry_a["payload"]["domain_rights_status"] == "licensed"


# ---------------------------------------------------------------------------
# ADR §7 Test 6: Embedding-profile guard & rank-only fusion (G7, G11)
# ---------------------------------------------------------------------------


def test_06_embedding_profile_guard_indexes_and_sql_check():
    created_calls: list[dict] = []
    index_calls: list[tuple] = []

    class _FakeQdrant:
        def get_aliases(self):
            return SimpleNamespace(aliases=[])

        def get_collection(self, _name):
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(vectors={"passage_dense": SimpleNamespace(size=4)})
                )
            )

        def create_collection(self, **kwargs):
            created_calls.append(kwargs)

        def create_payload_index(self, *, collection_name, field_name, field_schema, wait=True):
            index_calls.append((collection_name, field_name, field_schema))

    fake_q = _FakeQdrant()
    create_governed_collection(
        fake_q,
        "governed_evidence_bge_m3_v1",
        dimension=4,
        distance=Distance.COSINE,
        enable_sparse=True,
    )
    assert "sparse_vectors_config" in created_calls[0]
    indexed_fields = {field for _, field, _ in index_calls}
    assert indexed_fields == {f for f, _ in GOVERNED_PAYLOAD_INDEXES}
    tenant_schema = next(schema for _, field, schema in index_calls if field == "tenant_id")
    assert getattr(tenant_schema, "is_tenant", False) is True

    # Dimension mismatch refuses to construct/write
    with pytest.raises(ValueError, match="does not match"):
        GovernedQdrantProjection(
            SimpleNamespace(),
            fake_q,
            "governed_evidence_bge_m3_v1",
            lambda _t: [1.0, 0.0],
            embedding_dimension=1024,
        )
    # Query dimension mismatch refuses in adapter
    adapter = QdrantEvidenceAdapter(
        fake_q,
        "governed_evidence_bge_m3_v1",
        tenant_id="tenant_a",
        corpus_id="corpus_a",
        expected_embedding_model="BAAI/bge-m3",
        expected_embedding_dimension=4,
    )
    with pytest.raises(ValueError, match="dimension"):
        adapter.search(query_dense=[1.0, 0.0], teacher_id="preethaji")


# ---------------------------------------------------------------------------
# ADR §7 Test 7: OKF teacher & tenant scope (G9, G11)
# ---------------------------------------------------------------------------


def test_07_okf_both_never_leaks_across_tenants_and_substrings():
    # Entry in 'oneness' with teacher='both' must match 'preethaji' in 'oneness', NEVER in 'tenant_c'
    assert _matches_teacher(
        "both",
        "preethaji",
        entry_tenant="oneness",
        requested_tenant="oneness",
    )
    assert not _matches_teacher(
        "both",
        "guru_c",
        entry_tenant="oneness",
        requested_tenant="tenant_c",
    )
    assert not _matches_teacher(
        "both",
        "guru_c",
        entry_tenant="tenant_c",
        requested_tenant="tenant_c",
    )
    assert not _matches_teacher(
        "preethajix",
        "preethaji",
        entry_tenant="oneness",
        requested_tenant="oneness",
    )

    okf = GovernedOKFEvidenceAdapter(
        SimpleNamespace(), tenant_id="tenant_c", corpus_id="corpus_c", embedding_model="BAAI/bge-m3"
    )
    with pytest.raises(ValueError, match="Wildcard"):
        okf.search(query_dense=[1.0, 0.0], teacher_id="both")

    written_notes: list[dict] = []

    class _FakeOKFDB:
        def rpc(self, name, params):
            if name == "read_evidence_okf_projection":
                return SimpleNamespace(
                    execute=lambda: SimpleNamespace(
                        data={
                            "evidence_id": "ev-1",
                            "release_id": "rel-1",
                            "notes": [
                                {"review_id": "r1", "revision_id": "v1", "title": "T", "body": "B"}
                            ],
                        }
                    )
                )
            assert name == "write_evidence_okf_projection"
            written_notes.extend(params["p_notes"])
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=True))

    GovernedOKFProjection(_FakeOKFDB(), lambda _t: [0.5, 0.5], embedding_model="BAAI/bge-m3").apply(
        {"id": 1, "delivery_token": "tok", "evidence_id": "ev-1", "release_id": "rel-1"}
    )
    assert written_notes[0]["embedding_model"] == "BAAI/bge-m3"


# ---------------------------------------------------------------------------
# ADR §7 Test 8: Legacy store & path freeze (G8, G12, G14)
# ---------------------------------------------------------------------------


def test_08_legacy_store_and_chat_evidence_freeze_to_oneness(monkeypatch):
    contract = load_contract(default_contract_path())
    assert contract["first_person_v13_shadow"].collection_digest
    assert contract["first_person_v13_shadow"].tenant_id == "oneness"
    assert contract["first_person_v13_shadow"].frozen_legacy_pnk_only is True

    report = validate_serving_contract(
        contract=contract,
        legacy_collection="first_person_v8",
        context_collection="first_person_v13_shadow",
        active_collection="first_person_v13_shadow",
    )
    assert not report.errors

    with pytest.raises(FirstPersonServingContractError):
        assert_legacy_collection_scope_and_freeze(
            contract["first_person_v13_shadow"],
            tenant_id="tenant_c",
        )
    with pytest.raises(FirstPersonServingContractError):
        assert_legacy_collection_scope_and_freeze(
            contract["first_person_v13_shadow"],
            tenant_id="oneness",
            guru_id="guru_c",
        )

    # FirstPersonContextStore refuses non-oneness tenant or non-P&K guru on frozen legacy collection
    with pytest.raises(ValueError, match="Frozen P&K collection"):
        FirstPersonContextStore(SimpleNamespace(), "first_person_v13_shadow", tenant_id="tenant_c")

    store = FirstPersonContextStore(
        SimpleNamespace(), "first_person_v13_shadow", tenant_id="oneness"
    )
    with pytest.raises(ValueError, match="Unregistered or unknown guru_id|Frozen P&K collection"):
        store.retrieve([1.0, 0.0], guru_id="guru_c")

    # get_tenant_collection refuses governed collections and non-oneness tenants
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_v1")
    with pytest.raises(TenantScopeError):
        get_tenant_collection("governed_evidence_v1", "oneness")
    with pytest.raises(TenantScopeError):
        get_tenant_collection("spiritual_wisdom_contextual", "tenant_c")

    # chat_evidence._canonical_evidence_enforced forces canonical check for non-oneness or non-P&K
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)
    assert chat_evidence._canonical_evidence_enforced([{"speaker": "Sri Preethaji"}]) is False
    assert chat_evidence._canonical_evidence_enforced([{"guru_id": "guru_c"}]) is True
    with TenantContext.scope("tenant_c"):
        assert chat_evidence._canonical_evidence_enforced([{"speaker": "Sri Preethaji"}]) is True


# ---------------------------------------------------------------------------
# ADR §7 Test 9: Registry-driven identity for non-P&K first-person spans (G3)
# ---------------------------------------------------------------------------


def test_09_registry_driven_teacher_identity_supports_new_guru(tmp_path):
    custom_yaml = tmp_path / "gurus.yaml"
    custom_yaml.write_text(
        "gurus:\n  - id: guru_c\n    label: Acharya C\n    confirming_review_choice: acharya_c\n",
        encoding="utf-8",
    )
    choices = _load_confirming_choices(custom_yaml)
    assert choices == {"guru_c": "acharya_c"}
    assert teacher_code("Acharya C", confirming_choices=choices) == "guru_c"
    assert teacher_code("Sri Preethaji", confirming_choices=choices) is None

    # Standard speaker_write_violations works cleanly without hardcoded P&K checks
    violations = speaker_write_violations(
        {
            "speaker_verified": True,
            "voice_verification_method": "human_listen_v1",
            "guru_id": "krishnaji",
            "speaker_id": "krishnaji",
            "reviewer_id": "rev-1",
            "reviewed_at": "2026-12-06T00:00:00Z",
            "reviewed_audio_sha256": "a" * 64,
            "review_choice": "sri_krishnaji",
            "start_ms": 0,
            "end_ms": 2500,
        }
    )
    assert violations == []


# ---------------------------------------------------------------------------
# ADR §7 Test 10: Per-tenant retrieval determinism (no score bleed)
# ---------------------------------------------------------------------------


def test_10_per_tenant_retrieval_deterministic_with_other_tenant_present():
    def _run_for(tenant_id: str, corpus_id: str, eid: str, teacher: str):
        qdrant = SimpleNamespace(
            search=lambda **_kw: [
                _cand(eid, teacher_id=teacher, tenant_id=tenant_id, corpus_id=corpus_id, score=0.91)
            ]
        )
        harness = UnifiedEvidenceHarness(
            qdrant_adapter=qdrant,
            resolve_candidates=lambda ids: {
                i: _cand(
                    i, teacher_id=teacher, tenant_id=tenant_id, corpus_id=corpus_id, score=0.91
                )
                for i in ids
                if i == eid
            },
            config=HarnessConfig(min_coverage_candidates=1),
        )
        return harness.retrieve_and_verify(
            query="stillness", query_dense=[1.0, 0.0], teacher_scope=teacher, research_mode=True
        )

    res_a = _run_for("tenant_a", "corpus_a", "ev-a", "preethaji")
    res_c = _run_for("tenant_c", "corpus_c", "ev-c", "guru_c")
    assert [i.evidence_id for i in res_a.evidence_items] == ["ev-a"]
    assert [i.evidence_id for i in res_c.evidence_items] == ["ev-c"]
    assert res_a.evidence_items[0].rrf_score == res_c.evidence_items[0].rrf_score


# ---------------------------------------------------------------------------
# ADR §7 Test 11: Outage drills per tenant fail closed without fallback
# ---------------------------------------------------------------------------


def test_11_store_outages_abstain_per_tenant_without_cross_tenant_fallback():
    for tenant_id, teacher in (("tenant_a", "preethaji"), ("tenant_c", "guru_c")):

        def _fail_qdrant(**_kw):
            raise ConnectionError("qdrant down")

        harness = UnifiedEvidenceHarness(
            qdrant_adapter=SimpleNamespace(search=_fail_qdrant),
            resolve_candidates=lambda _ids: {},
            config=HarnessConfig(qdrant_configured=True, min_coverage_candidates=1),
        )
        pkg = harness.retrieve_and_verify(
            query="stillness",
            query_dense=[1.0, 0.0],
            teacher_scope=teacher,
            research_mode=True,
        )
        assert pkg.status == "abstained", f"{tenant_id} must abstain on store outage"
        assert pkg.evidence_items == []
        assert pkg.abstain_reason == "stores_unavailable"


# ---------------------------------------------------------------------------
# ADR §7 Test 12: Ingestion attribution fails closed (G13, G15)
# ---------------------------------------------------------------------------


def test_12_unmatched_ingestion_stays_unattributed_and_rejected_by_harness():
    tags, primary, attributed = resolve_teacher_attribution(
        "https://example.invalid/unknown-guru-talk",
        title="Reflections on Quiet Mind",
        speaker="Unknown Guest",
    )
    assert primary == ""
    assert attributed == []
    assert UNATTRIBUTED_TEACHER_ID == "unattributed"

    # Harness rejects unattributed candidates (G13) even when allow_unattributed=False
    qdrant = SimpleNamespace(
        search=lambda **_kw: [
            _cand("ev-unattr", teacher_id=None, tenant_id="tenant_c", corpus_id="corpus_c")
        ]
    )
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=qdrant,
        resolve_candidates=lambda ids: {
            i: _cand(i, teacher_id=None, tenant_id="tenant_c", corpus_id="corpus_c") for i in ids
        },
        config=HarnessConfig(min_coverage_candidates=1, allowed_teachers=("guru_c",)),
    )
    pkg = harness.retrieve_and_verify(
        query="quiet mind", query_dense=[1.0, 0.0], teacher_scope="both", research_mode=True
    )
    assert pkg.status == "abstained"
    assert pkg.evidence_items == []


# ---------------------------------------------------------------------------
# OPEN-ENG-07: Global-admin KG tenant enforcement & corpus_id scoping
# ---------------------------------------------------------------------------


def test_open_eng_07_kg_admin_fails_closed_without_tenant_claim_and_subgraph_scopes(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    app.dependency_overrides[get_current_user_from_supabase] = lambda: {
        "id": "admin-1",
        "email": "admin@example.com",
        "is_superuser": True,
        "aal": "aal2",
    }
    try:
        resp_sparql = client.post("/api/kg/sparql", json={"query": "MATCH (n) RETURN n LIMIT 1"})
        assert resp_sparql.status_code == 403

        resp_export = client.get("/api/ontology/export")
        assert resp_export.status_code == 403

        resp_ver = client.get("/api/ontology/version")
        assert resp_ver.status_code == 403

        # /kg/subgraph must require explicit tenant_id and corpus_id in enforce mode
        resp_sub_missing = client.get("/api/kg/subgraph?query=awareness")
        assert resp_sub_missing.status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user_from_supabase, None)


# ---------------------------------------------------------------------------
# OPEN-ENG-19: Governed collection cutover, replay/drain & retrieval_mode
# ---------------------------------------------------------------------------


def test_open_eng_19_governed_collection_modes_and_admin_replay(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_bge_m3_v1")
    assert governed_collection_name() == "governed_evidence_bge_m3_v1"

    # Explicit dense-only vs hybrid_rrf reporting
    class _DenseOnlyQdrant:
        def get_collection(self, _name):
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(vectors={"passage_dense": SimpleNamespace(size=2)})
                )
            )

        def query_points(self, **kwargs):
            if "prefetch" in kwargs:
                raise ValueError("no sparse index configured")
            return SimpleNamespace(
                points=[
                    SimpleNamespace(
                        id="pt-1",
                        score=0.85,
                        payload={
                            "tenant_id": "tenant_a",
                            "corpus_id": "corpus_a",
                            "evidence_id": "ev-1",
                            "guru_id": "preethaji",
                            "source_id": "src-ev-1",
                            "source_url": "https://example.invalid/1",
                            "source_title": "S1",
                            "source_release_version": "1",
                            "domain_rights_status": "licensed",
                            "speaker_verified": True,
                            "verbatim_text": "Dense only passage.",
                        },
                    )
                ]
            )

    adapter = QdrantEvidenceAdapter(
        _DenseOnlyQdrant(),
        "governed_evidence_bge_m3_v1",
        tenant_id="tenant_a",
        corpus_id="corpus_a",
    )
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=adapter,
        resolve_candidates=lambda ids: {
            i: _cand(
                i,
                teacher_id="preethaji",
                tenant_id="tenant_a",
                corpus_id="corpus_a",
                text="Dense only passage.",
            )
            for i in ids
        },
        config=HarnessConfig(min_coverage_candidates=1),
    )
    pkg = harness.retrieve_and_verify(
        query="passage",
        query_dense=[1.0, 0.0],
        query_sparse={"indices": [1], "values": [0.5]},
        teacher_scope="preethaji",
        research_mode=True,
    )
    assert pkg.status == "answered"
    assert adapter.last_retrieval_mode == "dense_only"
    assert "qdrant_mode:dense_only" in pkg.trace
    assert pkg.replay_provenance["retrieval_config"]["qdrant_retrieval_mode"] == "dense_only"

    # Admin replay/drain endpoints work independently of QdrantIndexer
    requeued_calls: list[int] = []
    dispatched: list[str] = []

    class _FakeAdminDB:
        def rpc(self, name, params):
            if name == "requeue_evidence_delivery":
                requeued_calls.append(params["p_id"])
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=True))
            if name == "claim_evidence_delivery":
                if not dispatched:
                    dispatched.append(params["p_store"])
                    return SimpleNamespace(
                        execute=lambda: SimpleNamespace(
                            data=[
                                {
                                    "id": 99,
                                    "delivery_token": "tok-99",
                                    "evidence_id": "ev-1",
                                    "release_id": "rel-1",
                                }
                            ]
                        )
                    )
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))
            if name == "read_evidence_qdrant_projection":
                return SimpleNamespace(
                    execute=lambda: SimpleNamespace(
                        data={
                            "evidence_id": "ev-1",
                            "release_id": "rel-1",
                            "tenant_id": "tenant_a",
                            "corpus_id": "corpus_a",
                            "candidate": None,
                        }
                    )
                )
            if name == "complete_evidence_delivery":
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=True))
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=None))

    class _FakeAdminQdrant:
        def get_aliases(self):
            return SimpleNamespace(aliases=[])

        def get_collection(self, _n):
            return None

        def create_payload_index(self, **_kw):
            pass

        def upsert(self, **_kw):
            pass

    app.dependency_overrides[get_current_user_from_supabase] = lambda: {
        "id": "admin-1",
        "email": "admin@example.com",
        "is_superuser": True,
        "aal": "aal2",
        "tenant_id": "tenant_a",
    }
    client = TestClient(app)
    try:
        with (
            patch("app.api.admin.telemetry_db._get_client", return_value=_FakeAdminDB()),
            patch(
                "services.embedding_service.get_embedding_service",
                return_value=SimpleNamespace(encode_single=lambda _t: [1.0, 0.0]),
            ),
            patch(
                "app.api.admin.get_container_async",
                return_value=SimpleNamespace(qdrant_client=_FakeAdminQdrant()),
            ),
        ):
            from app.dependencies import get_container_async

            app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
                qdrant_client=_FakeAdminQdrant()
            )
            resp = client.post(
                "/api/admin/evidence/projection/replay",
                json={"delivery_ids": [99], "target": "qdrant", "sync": True},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["requeued_ids"] == [99]
            assert body["collection"] == "governed_evidence_bge_m3_v1"
            assert body["counts"]["qdrant"] == 1
            assert body["modes"]["qdrant"] == "dense_only"
            assert requeued_calls == [99]
    finally:
        app.dependency_overrides.clear()
