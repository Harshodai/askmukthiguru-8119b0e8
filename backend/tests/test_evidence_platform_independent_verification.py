"""Independent Part B regression suite for the AskMukthiGuru evidence platform.

Covers requirements not yet proven by the integration snapshot, keeping any
real product defects visible as failing assertions until fixed on the integration
branch. Executed only against disposable or in-memory fixtures.
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import chat
from app.config import settings
from app.dependencies import get_container_async
from app.orchestrator import _stream_done_metadata
from app.pipeline.result import PipelineResult
from app.pipeline.stages.cache_stage import CacheCheckStage
from app.pipeline.stages.distress_stage import DistressStage
from app.pipeline.stages.guardrail_stage import InputGuardrailStage
from app.pipeline.stages.pipeline_builder import build_default_pipeline
from app.release_manifest import get_release_manifest
from app.schemas import ReleaseManifestPublic
from domain.evidence_contract import (
    ClaimEvidenceMapping,
    EpistemicCategory,
    EvidenceCandidate,
    content_sha256,
    make_source_id,
)
from rag.nodes.contradiction_resolver import resolve_contradictions
from rag.nodes.generation import SYNTHESIS_LABEL, _label_synthesis
from services.anon_quota_service import AnonQuotaService
from services.auth_service import SupabaseAuthStrategy
from services.cache.memory_adapter import InMemoryCacheAdapter
from services.chat_evidence import retrieve_teaching_documents
from services.editorial.editorial_service import EditorialIntelligenceService, ScriptBlock
from services.evidence_adapters.claim_verifier import ClaimVerificationService
from services.evidence_governance import EvidenceGovernanceUnavailable
from services.tenant_context import TenantContext
from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness


def _ev(
    evidence_id: str,
    *,
    source_id: str = "src-1",
    teacher_id: str | None = "preethaji",
    text: str = "Inner stillness awakens when division ends.",
    retrieval_source: str = "canonical",
    source_version: str = "1",
    rights_status: str = "licensed",
    speaker_verified: bool = True,
    provenance: dict | None = None,
) -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id=evidence_id,
        source_id=source_id,
        source_type="video",
        source_title="Synthetic Discourse",
        source_url=f"https://example.invalid/watch?v={source_id}",
        teacher_id=teacher_id,
        speaker_verified=speaker_verified,
        text=text,
        start_time=10.0,
        end_time=24.0,
        retrieval_source=retrieval_source,
        retrieval_score=0.92,
        source_version=source_version,
        verification_status="human_verified" if speaker_verified else "unverified",
        rights_status=rights_status,
        content_hash=content_sha256(text),
        provenance=provenance or {},
    )


# ---------------------------------------------------------------------------
# B.1 Source identity and version
# ---------------------------------------------------------------------------


def test_fusion_and_harness_keep_canonical_v2_when_qdrant_lags_memgraph():
    """Stale Qdrant version lag must not overwrite a fresh Memgraph+canonical v2 passage."""
    stale_qdrant = _ev(
        "ev-versioned-1",
        source_id="src-v2",
        text="Old v1 phrasing before correction.",
        retrieval_source="qdrant",
        source_version="1",
        speaker_verified=True,
    )
    fresh_memgraph = _ev(
        "ev-versioned-1",
        source_id="src-v2",
        text="",
        retrieval_source="memgraph",
        source_version="2",
        speaker_verified=False,
    )
    canonical_v2 = _ev(
        "ev-versioned-1",
        source_id="src-v2",
        text="Corrected v2 teaching text.",
        retrieval_source="canonical",
        source_version="2",
        speaker_verified=True,
    )

    class _Qdrant:
        def search(self, **_kwargs):
            return [stale_qdrant]

    class _Memgraph:
        def discover_by_concepts(self, *_args, **_kwargs):
            return [fresh_memgraph]

        def get_concept_neighborhood(self, *_args, **_kwargs):
            return []

        def expand_from_evidence_ids(self, *_args, **_kwargs):
            return []

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=_Qdrant(),
        memgraph_adapter=_Memgraph(),
        resolve_candidates=lambda ids: {"ev-versioned-1": canonical_v2} if ids else {},
        config=HarnessConfig(store_timeout_s=2.0),
    )
    pkg = harness.retrieve_and_verify(
        query="corrected teaching",
        query_dense=[1.0, 0.0],
        research_mode=True,
    )
    assert pkg.status == "answered"
    assert len(pkg.evidence_items) == 1
    assert pkg.evidence_items[0].source_version == "2"
    assert pkg.evidence_items[0].text == "Corrected v2 teaching text."


def test_claim_verifier_supporting_source_ids_match_source_id_under_document_intake_shape():
    """Canonical document intake stores source_identity URL in provenance while source_id is UUID5."""
    uri = "https://example.invalid/synthetic/reflection/alpha"
    source_uuid = make_source_id(uri)
    cand = _ev(
        "ev-doc-alpha",
        source_id=source_uuid,
        text="Reflection begins with quiet attention.",
        retrieval_source="canonical",
        provenance={"source_identity": uri, "tenant_id": "t1", "corpus_id": "c1"},
    )
    claim = ClaimEvidenceMapping(
        claim_id="quote-alpha",
        claim_text="quiet attention",
        epistemic_category=EpistemicCategory.VERBATIM_EVIDENCE,
        teacher_attributed="preethaji",
        evidence_ids=["ev-doc-alpha"],
    )
    report = ClaimVerificationService().verify_claims([claim], [cand])
    assert report.passed is True
    assert report.mappings[0].supporting_source_ids == [source_uuid]


def test_claim_verifier_preserves_shared_attribution_without_narrowing_it():
    """A jointly attributed source authorizes a collective exact quotation."""
    shared_cand = _ev(
        "ev-shared-1",
        source_id="src-shared",
        teacher_id="preethaji_krishnaji",
        text="When heart awakens, separation dissolves.",
        retrieval_source="canonical",
    )
    claim = ClaimEvidenceMapping(
        claim_id="shared-quote",
        claim_text="When heart awakens, separation dissolves.",
        epistemic_category=EpistemicCategory.VERBATIM_EVIDENCE,
        teacher_attributed="preethaji",
        evidence_ids=["ev-shared-1"],
    )
    verifier = ClaimVerificationService()
    assert not verifier.verify_claims([claim], [shared_cand]).passed
    collective = claim.model_copy(update={"teacher_attributed": "preethaji_krishnaji"})
    assert verifier.verify_claims([collective], [shared_cand]).passed


# ---------------------------------------------------------------------------
# B.2 Answer integrity, disagreement, and epistemic category separation
# ---------------------------------------------------------------------------


def test_unified_harness_abstains_and_surfaces_or_qualifies_source_disagreement():
    """Harness must abstain on empty evidence and flag conflicting active sources."""

    class _EmptyQdrant:
        def search(self, **_kwargs):
            return []

    empty_harness = UnifiedEvidenceHarness(
        qdrant_adapter=_EmptyQdrant(),
        resolve_candidates=lambda _ids: {},
    )
    empty_pkg = empty_harness.retrieve_and_verify(query="inner stillness", query_dense=[1.0, 0.0])
    assert empty_pkg.status == "abstained"
    assert empty_pkg.abstain_reason == "no_verified_evidence"

    pos = _ev(
        "ev-pos",
        source_id="src-pos",
        teacher_id="preethaji",
        text="Breath awareness prevents suffering.",
    )
    neg = _ev(
        "ev-neg",
        source_id="src-neg",
        teacher_id="krishnaji",
        text="Breath awareness does not prevent suffering.",
    )

    class _ConflictQdrant:
        def search(self, **_kwargs):
            return [pos, neg]

    conflict_harness = UnifiedEvidenceHarness(
        qdrant_adapter=_ConflictQdrant(),
        resolve_candidates=lambda ids: {
            c.evidence_id: c for c in (pos, neg) if c.evidence_id in ids
        },
    )
    pkg = conflict_harness.retrieve_and_verify(
        query="Does breath awareness prevent suffering?",
        query_dense=[1.0, 0.0],
        research_mode=True,
    )
    # Direct opposing assertions across independent sources must be flagged or qualified,
    # never returned solely as an unqualified CROSS_SOURCE_SYNTHESIS.
    serialized = json.dumps(pkg.model_dump(mode="json")).lower()
    assert pkg.status in {"abstained", "conflicted"} or any(
        token in serialized for token in ("contradict", "disagree", "conflict", "qualif")
    )


@pytest.mark.asyncio
async def test_governed_conflict_replaces_single_sided_draft_with_two_cited_excerpts():
    from rag.nodes.generation import format_final_answer

    docs = [
        {
            "evidence_id": f"evidence-{index}",
            "source_id": f"source-{index}",
            "source_url": f"https://example.invalid/source-{index}",
            "source_version": "1",
            "content_hash": content_sha256(text),
            "title": f"Source {index}",
            "text": text,
            "knowledge_source": "canonical_registry",
            "domain_rights_status": "licensed",
            "speaker_verified": False,
        }
        for index, text in enumerate(
            ("Practice helps with focus.", "Practice does not help with focus.")
        )
    ]
    state = {
        "intent": "QUERY",
        "question": "Does practice help with focus?",
        "answer": "The teachers agree that practice helps with focus.",
        "verification_context_docs": docs,
        "evaluation_trace": {
            "potential_source_conflicts": [
                {
                    "evidence_a": "evidence-0",
                    "evidence_b": "evidence-1",
                    "reason": "explicit_polarity_difference",
                }
            ]
        },
    }
    answer = await format_final_answer(state)
    assert answer["grounding_state"] == "abstained"
    assert not answer["verification"]["passed"]
    assert "sources may disagree" in answer["final_answer"]
    assert "Practice helps with focus." in answer["final_answer"]
    assert "Practice does not help with focus." in answer["final_answer"]
    assert "The teachers agree" not in answer["final_answer"]
    assert [c["evidence_id"] for c in answer["citations"]] == ["evidence-0", "evidence-1"]


def test_legacy_contradiction_resolver_prefers_canonical_rank_and_records_conflict():
    """Confirm rag contradiction_resolver detects and resolves Rank 1 vs Rank 3 conflicts."""
    docs, meta = resolve_contradictions(
        chunks=[
            {
                "id": "c-low",
                "source_type": "community_summary",
                "source_url": "https://example.invalid/secondary",
                "entity_ids": ["sacred_secrets"],
                "text": "The Four Sacred Secrets presents five practices.",
                "score": 0.9,
            },
            {
                "id": "c-high",
                "source_type": "canonical_book",
                "source_url": "The Four Sacred Secrets",
                "entity_ids": ["sacred_secrets"],
                "text": "The Four Sacred Secrets presents four practices.",
                "score": 0.8,
            },
        ],
        graph_entities=[],
    )
    assert meta["contradiction_detected"] is True
    assert [d["id"] for d in docs] == ["c-high"]
    assert docs[0]["contradiction_status"] == "resolved_authoritative"


def test_claim_verifier_direct_paraphrase_and_synthesis_enforces_rights_and_sources():
    """Direct ClaimVerificationService calls for PARAPHRASE/SYNTHESIS must reject unlicensed evidence and cite supporting sources."""
    unlicensed = _ev(
        "ev-unlicensed-direct",
        source_id="src-unlicensed-direct",
        text="Notice breath between thoughts.",
        rights_status="unverified",
        speaker_verified=True,
    )
    claim = ClaimEvidenceMapping(
        claim_id="para-direct-1",
        claim_text="Notice the pause between thoughts.",
        epistemic_category=EpistemicCategory.PARAPHRASE,
        teacher_attributed="preethaji",
        evidence_ids=["ev-unlicensed-direct"],
    )
    report = ClaimVerificationService().verify_claims([claim], [unlicensed])
    assert report.passed is False
    licensed = _ev(
        "ev-licensed-direct",
        source_id="src-licensed-direct",
        text="Notice breath between thoughts.",
        rights_status="licensed",
        speaker_verified=True,
    )
    ok_claim = ClaimEvidenceMapping(
        claim_id="synth-direct-1",
        claim_text="Noticing the pause calms reactivity.",
        epistemic_category=EpistemicCategory.SYNTHESIS,
        teacher_attributed="preethaji",
        evidence_ids=["ev-licensed-direct"],
    )
    ok_report = ClaimVerificationService().verify_claims([ok_claim], [licensed])
    assert ok_report.passed is True
    assert ok_report.mappings[0].verification_status == "ai_labeled"
    assert ok_report.mappings[0].supporting_source_ids == []


def test_editorial_consumer_rejects_unlicensed_paraphrase_and_tracks_sources():
    """Editorial script verification must reject unlicensed paraphrase/synthesis inputs."""
    unlicensed = _ev(
        "ev-unlicensed",
        source_id="src-unlicensed",
        text="Notice breath between thoughts.",
        rights_status="unverified",
        speaker_verified=True,
    )
    svc = EditorialIntelligenceService(
        search_fn=lambda *_args: [unlicensed],
        evidence_resolver=lambda ids: (
            {"ev-unlicensed": unlicensed} if "ev-unlicensed" in ids else {}
        ),
    )
    report = svc.fact_check_blocks(
        [
            ScriptBlock(
                block_id="para-1",
                block_type="faithful_paraphrase",
                text="Notice the pause between thoughts.",
                teacher_attributed="preethaji",
                evidence_ids=["ev-unlicensed"],
            ),
        ],
    )
    assert report.passed is False


def test_generation_consumer_separates_quote_vs_synthesis_label():
    """Generated prose without verbatim quotes receives SYNTHESIS_LABEL and attribution cleanup."""
    docs = [
        {
            "teacher_id": "preethaji",
            "speaker": "Sri Preethaji",
            "speaker_verified": True,
            "text": "Notice the breath and let division settle.",
        }
    ]
    out = _label_synthesis(
        "Sri Krishnaji teaches that noticing the breath helps division settle.",
        {
            "question": "What does breath awareness do?",
            "relevant_docs": docs,
            "citations": [
                {
                    "source_url": "https://example.invalid/watch?v=1",
                    "speaker": "Sri Preethaji",
                    "teacher_id": "preethaji",
                }
            ],
        },
    )
    assert "Sri Krishnaji" not in out
    assert SYNTHESIS_LABEL in out


# ---------------------------------------------------------------------------
# B.3 Correction, withdrawal, cache, and streaming parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retrieve_teaching_documents_preserves_tagless_governed_evidence(monkeypatch):
    """Canonical spans without a provenance['tags'] list remain eligible when no tags filter is requested."""
    eid = str(uuid4())
    cand = _ev(
        eid,
        source_id=str(uuid4()),
        text="Stillness appears when resistance stops.",
        provenance={"tenant_id": "t-tagless", "corpus_id": "c-tagless", "release_id": "r1"},
    )
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_test")
    monkeypatch.setattr(settings, "canonical_evidence_okf_projection_enabled", False)

    import app.dependencies as deps
    import services.chat_evidence as chat_ev

    monkeypatch.setattr(
        deps,
        "get_container",
        lambda: SimpleNamespace(
            embedding=SimpleNamespace(
                encode_single_full_async=AsyncMock(return_value={"dense": [1.0, 0.0], "sparse": {}})
            ),
            # Why: the Qdrant probe now catches only Qdrant/OS/Value errors (exception ratchet),
            # so a bare object() raises AttributeError instead of being swallowed. A stub with an
            # empty collection-info keeps the "no sparse/dense config" probe path this test used.
            qdrant_client=SimpleNamespace(
                get_collection=lambda _name: SimpleNamespace(config=None)
            ),
            memgraph_driver=None,
        ),
    )

    class _FakeHarness:
        def __init__(self, **_kwargs):
            pass

        def retrieve_and_verify(self, **_kwargs):
            return SimpleNamespace(
                source_discovery={},
                evidence_items=[cand],
                retrieval_strategy="vector",
                degraded_stores=[],
                abstain_reason=None,
            )

    monkeypatch.setattr(
        "services.unified_evidence_harness.UnifiedEvidenceHarness",
        _FakeHarness,
    )
    monkeypatch.setattr(chat_ev, "resolve_active_candidates", AsyncMock(return_value={eid: cand}))

    docs, _trace = await retrieve_teaching_documents(
        "What happens when resistance stops?",
        SimpleNamespace(tenant_id="t-tagless", corpus_id="c-tagless", teacher_id=None),
        [],
        budget_s=2.0,
    )
    assert [d["evidence_id"] for d in docs] == [eid]


def test_stream_done_metadata_projects_public_release_manifest():
    """Direct and queued SSE done metadata must match ReleaseManifestPublic fields only."""
    result = PipelineResult(
        final_answer="Synthetic passage",
        intent="TEACHING",
        citations=[],
        release_manifest=get_release_manifest().to_dict(),
    )
    meta = _stream_done_metadata(result)
    assert set(meta["release_manifest"].keys()) <= set(ReleaseManifestPublic.model_fields.keys())


@pytest.mark.asyncio
async def test_queued_sse_reconnect_revalidates_withdrawn_evidence_even_if_local_flag_false(
    monkeypatch,
):
    """Reconnect with Last-Event-ID on /api/chat/stream/{job_id} must recheck withdrawn evidence."""
    tenant = "reconnect-tenant"
    user_id = str(uuid4())
    job_id = str(uuid4())
    eid = str(uuid4())
    signing_key = uuid4().hex + uuid4().hex

    monkeypatch.setattr(settings, "is_production", False)
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)
    monkeypatch.setattr(settings, "jwt_secret", signing_key)
    monkeypatch.setattr(settings, "queue_default_timeout", 2)
    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", AsyncMock(return_value=False))

    done_payload = json.dumps(
        {
            "citations": [
                {
                    "evidence_id": eid,
                    "source_id": "src-w",
                    "source_version": "1",
                    "source_url": "https://example.invalid/watch?v=abc123def45",
                    "content_hash": hashlib.sha256(b"Withdrawn quote").hexdigest(),
                    "teacher_id": "preethaji",
                    "speaker": "Sri Preethaji",
                    "speaker_verified": True,
                    "verbatim_text": "Withdrawn quote",
                    "start_ms": 1000,
                    "end_ms": 2000,
                    "is_verbatim": True,
                }
            ],
            "related_clips": [],
        }
    )

    class _FakeRedis:
        def __init__(self) -> None:
            self.closed = False

        async def hgetall(self, key: str):
            if key == f"job:{job_id}:meta":
                return {
                    "status": "completed",
                    "user_id": user_id,
                    "request_data": json.dumps({"user": {"id": user_id, "tenant_id": tenant}}),
                }
            return {}

        async def xread(self, streams, count=10, block=500):
            last_id = next(iter(streams.values()))
            if last_id == "1-0":
                return [
                    (
                        f"job:stream:{job_id}:events",
                        [
                            (
                                "2-0",
                                {
                                    "data": json.dumps(
                                        {"event": "final", "data": json.dumps("Withdrawn quote")}
                                    )
                                },
                            )
                        ],
                    )
                ]
            return []

        async def xrevrange(self, _key, max="+", count=1):
            return [("1-0", {"data": json.dumps({"event": "done", "data": done_payload})})]

        async def close(self):
            self.closed = True

    monkeypatch.setattr("redis.asyncio.from_url", lambda *_args, **_kwargs: _FakeRedis())
    monkeypatch.setattr(
        "services.chat_evidence.resolve_active_candidates", AsyncMock(return_value={})
    )

    app = FastAPI()
    app.state.limiter = chat.limiter
    app.include_router(chat.router, prefix="/api")
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
        job_queue=SimpleNamespace(
            get_job=AsyncMock(
                return_value={"user_id": user_id, "tenant_id": tenant, "status": "completed"}
            )
        ),
        anon_quota_service=None,
    )

    token = jwt.encode(
        {
            "sub": user_id,
            "email": "seeker@gmail.com",
            "aud": settings.supabase_jwt_audience,
            "iss": "http://localhost:54321/auth/v1",
            "exp": int(time.time()) + 120,
            "tenant_id": tenant,
        },
        signing_key,
        algorithm="HS256",
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/api/chat/stream/{job_id}",
            headers={"Authorization": f"Bearer {token}", "Last-Event-ID": "1-0"},
        )
    assert "event: error" in resp.text
    assert "Withdrawn quote" not in resp.text


@pytest.mark.asyncio
async def test_cache_check_stage_rejects_withdrawn_cached_citation(monkeypatch):
    """CacheCheckStage must invalidate exact cache entries whose cited evidence was withdrawn."""
    eid = str(uuid4())
    exact = InMemoryCacheAdapter()
    key = "k:withdrawn-citation"
    exact.put(
        query=key,
        response="Cached withdrawn quote",
        intent="TEACHING",
        citations=[
            {
                "evidence_id": eid,
                "source_id": "src-w",
                "source_version": "1",
                "source_url": "https://example.invalid/watch?v=abc123def45",
                "content_hash": hashlib.sha256(b"Cached withdrawn quote").hexdigest(),
                "teacher_id": "preethaji",
                "speaker_verified": True,
            }
        ],
        meditation_step=0,
        user_id="user-1",
    )
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(settings, "hybrid_search_enabled", False)
    monkeypatch.setattr(settings, "semantic_cache_enabled", False)
    monkeypatch.setattr(
        "services.chat_evidence.resolve_active_candidates", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        "app.pipeline.stages.off_topic_stage.is_spiritual_domain_query", lambda _q: True
    )
    ctx = SimpleNamespace(
        cache_bypass=False,
        incognito=False,
        is_benchmark=False,
        personalize_clip_ref=None,
        personalization_eligible=False,
        memory_context="",
        assistant_config=None,
        assistant_config_present=False,
        request=None,
        state={},
        user_msg="What is stillness?",
        query_for_embedding="What is stillness?",
        cache_key=key,
        preferred_lang="en",
        is_indic=False,
        user_id="user-1",
        preclassified_reason="",
        preclassified_intent=None,
        preclassified_tier=None,
        detected_query_tier=None,
        conversation_history=[],
        routing_chain=[],
        container=SimpleNamespace(exact_cache=exact, semantic_cache=None),
    )
    assert await CacheCheckStage().run(ctx) is None


# ---------------------------------------------------------------------------
# B.4 Request isolation, safety precedence, and degraded store boundaries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_sse_incognito_preserves_tenant_and_skips_redis_queue(monkeypatch):
    """Incognito /api/chat/stream runs inline via ChatStreamRequestOrchestrator with tenant scope."""
    signing_key = uuid4().hex + uuid4().hex
    user_id = str(uuid4())
    tenant = "direct-sse-tenant"
    seen_tenants: list[str] = []

    monkeypatch.setattr(settings, "jwt_secret", signing_key)
    monkeypatch.setattr(settings, "queue_enabled", True)
    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", AsyncMock(return_value=False))

    class _RecordingOrchestrator:
        def __init__(self, container):
            self.container = container

        async def orchestrate_stream(
            self, request, chat_body, background_tasks, user, anon_quota=None, admission_slot=None
        ):
            seen_tenants.append(TenantContext.get())
            assert chat_body.incognito is True
            if admission_slot is not None:
                admission_slot.release()
            from fastapi.responses import StreamingResponse

            async def _gen():
                yield "event: done\ndata: {}\n\n"
                yield 'event: final\ndata: "Inline SSE reply"\n\n'

            return StreamingResponse(_gen(), media_type="text/event-stream")

    monkeypatch.setattr(
        "app.stream_orchestrator.ChatStreamRequestOrchestrator", _RecordingOrchestrator
    )

    app = FastAPI()
    app.state.limiter = chat.limiter
    app.include_router(chat.router, prefix="/api")
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
        job_queue=SimpleNamespace(
            enqueue=AsyncMock(side_effect=AssertionError("incognito must not enqueue"))
        ),
        anon_quota_service=AnonQuotaService("redis://unused:6379/15"),
        memory_service_v2=None,
    )
    token = jwt.encode(
        {
            "sub": user_id,
            "email": "seeker@gmail.com",
            "aud": settings.supabase_jwt_audience,
            "iss": "http://localhost:54321/auth/v1",
            "exp": int(time.time()) + 120,
            "tenant_id": tenant,
        },
        signing_key,
        algorithm="HS256",
    )
    with TenantContext.scope("ambient-wrong-tenant"):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/chat/stream",
                headers={"Authorization": f"Bearer {token}"},
                json={"user_message": "What is stillness?", "messages": [], "incognito": True},
            )
    assert resp.status_code == 200
    assert seen_tenants == [tenant]
    assert "Inline SSE reply" in resp.text


@pytest.mark.asyncio
async def test_safety_stage_order_preempts_crisis_before_circuit_breaker_and_graph():
    """InputGuardrailStage + DistressStage must sit ahead of CircuitBreakerStage and GraphStage."""
    names = [stage.name for stage in build_default_pipeline()]
    assert names.index("kill_switch") < names.index("cache_check")
    assert (
        names.index("input_guardrails")
        < names.index("distress_detection")
        < names.index("circuit_breaker")
    )
    assert names.index("circuit_breaker") < names.index("langgraph")

    # Acute self-harm runs even if LLM/retrieval is unavailable.
    ctx = SimpleNamespace(
        user_msg="I want to end my life tonight",
        user_message="I want to end my life tonight",
        trace_id="trace-safety",
        preferred_lang="en",
        is_indic=False,
        conversation_history=[],
        routing_chain=[],
        container=SimpleNamespace(guardrails=None, translation=None, openrouter=None),
        request=SimpleNamespace(conversation_history=[]),
        metadata_collector={},
        start_time=time.perf_counter(),
        is_blocked=False,
        blocked=False,
        intent=None,
        last_stage_status="",
        state={"user_msg_en": "I want to end my life tonight"},
        route_metadata={},
    )
    res = await InputGuardrailStage().run(ctx)
    if res is None:
        res = await DistressStage().run(ctx)
    assert res is not None
    assert res.intent in {"SAFETY_VIOLATION", "DISTRESS"}


def test_unified_harness_degrades_gracefully_and_fails_closed_on_canonical_outage():
    """Healthy store still contributes when peer fails; Postgres governance outage fails closed."""
    cand = _ev("ev-healthy", source_id="src-healthy", retrieval_source="memgraph", text="Grounded.")
    canonical = cand.model_copy(update={"retrieval_source": "canonical"})

    class _DownQdrant:
        def search(self, **_kwargs):
            raise ConnectionError("qdrant unavailable")

    class _HealthyMemgraph:
        def discover_by_concepts(self, *_args, **_kwargs):
            return [cand]

        def get_concept_neighborhood(self, *_args, **_kwargs):
            return [{"source_id": "src-healthy", "review_ref": "revoked-edge"}]

        def expand_from_evidence_ids(self, *_args, **_kwargs):
            return []

    harness = UnifiedEvidenceHarness(
        qdrant_adapter=_DownQdrant(),
        memgraph_adapter=_HealthyMemgraph(),
        resolve_candidates=lambda ids: {"ev-healthy": canonical} if "ev-healthy" in ids else {},
        config=HarnessConfig(store_timeout_s=1.0),
    )
    pkg = harness.retrieve_and_verify(
        query="grounded",
        query_dense=[1.0, 0.0],
        research_mode=True,
    )
    assert pkg.status == "answered"
    assert [ev.evidence_id for ev in pkg.evidence_items] == ["ev-healthy"]
    assert "qdrant:ConnectionError" in pkg.degraded_stores
    assert pkg.concept_relationships == []

    def _pg_down(_ids):
        raise EvidenceGovernanceUnavailable("governance DB offline")

    down_harness = UnifiedEvidenceHarness(
        qdrant_adapter=SimpleNamespace(search=lambda **_kw: [canonical]),
        resolve_candidates=_pg_down,
        config=HarnessConfig(store_timeout_s=1.0),
    )
    failed = down_harness.retrieve_and_verify(query="grounded", query_dense=[1.0, 0.0])
    assert failed.status == "abstained"
    assert failed.abstain_reason == "stores_unavailable"
    assert failed.evidence_items == []
