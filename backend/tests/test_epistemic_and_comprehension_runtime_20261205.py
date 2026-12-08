"""Tests for Slice 2: first-class epistemic_category & multi-turn comprehension recovery runtime."""

from __future__ import annotations

import asyncio
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from app.chat_engine import ChatEngine
from app.config import settings
from app.dependencies import get_container_async
from app.main import app
from app.orchestrator import ChatRequestOrchestrator, _coerce_citations, _stream_done_metadata
from app.pipeline.stages import first_person_bridge as bridge_module
from app.pipeline.stages.context import PipelineContext
from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage
from app.schemas import ChatRequest, ChatResponse, Citation
from domain.evidence_contract import EpistemicCategory, EvidenceCandidate
from services import chat_evidence
from services.chat_epistemic import (
    classify_chat_epistemic_category,
    classify_citation_epistemic_category,
    tag_citations_epistemic_category,
)
from services.first_person_pipeline import FirstPersonPipelineResult
from services.seeker import consent
from services.tenant_context import TenantContext


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clip_cit(eid: str, vid: str, text: str, **over):
    cit = {
        "evidence_id": eid,
        "source_id": f"src-{vid}",
        "source_version": "1",
        "content_hash": _sha(text),
        "point_id": f"{vid}@10s",
        "video_id": vid,
        "start_ms": 10_000,
        "end_ms": 20_000,
        "timestamp_seconds": 10.0,
        "speaker": "Sri Preethaji",
        "teacher_id": "preethaji",
        "speaker_verified": True,
        "transcript_hash": _sha(text),
        "verbatim_text": text,
        "text_snippet": text,
        "source_url": f"https://www.youtube.com/watch?v={vid}&t=10s",
        "video_url": f"https://www.youtube.com/watch?v={vid}",
        "is_verbatim": True,
        "first_person_eligible": True,
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "caption_status": "reviewed",
    }
    cit.update(over)
    return cit


# ---------------------------------------------------------------------------
# 1. Epistemic classification unit & serializer tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_chat_epistemic_classifications_and_verbatim_guard():
    fp_cit = _clip_cit("ev-1", "vid11111111", "Observation dissolves conflict.")
    assert (
        classify_chat_epistemic_category(
            grounding_state="grounded",
            route_decision="first_person_bridge",
            route_metadata={"fp_served": True},
            citations=[fp_cit],
            citations_verified=True,
        )
        == EpistemicCategory.VERBATIM_EVIDENCE.value
    )

    corrected = {**fp_cit, "epistemic_category": "verified_correction"}
    assert (
        classify_chat_epistemic_category(
            grounding_state="grounded",
            route_decision="first_person_bridge",
            route_metadata={"fp_served": True},
            citations=[corrected],
            citations_verified=True,
        )
        == EpistemicCategory.VERIFIED_CORRECTION.value
    )

    # Multi-source RAG synthesis must NEVER be tagged verbatim_evidence
    rag_cits = [
        {"url": "https://example.org/a", "source_id": "s1", "is_verbatim": True},
        {"url": "https://example.org/b", "source_id": "s2", "is_verbatim": True},
    ]
    assert (
        classify_chat_epistemic_category(
            grounding_state="grounded",
            route_decision="standard",
            citations=rag_cits,
            citations_verified=True,
        )
        == EpistemicCategory.SYNTHESIS.value
    )

    # Single-source verified RAG prose -> paraphrase (never verbatim_evidence)
    assert (
        classify_chat_epistemic_category(
            grounding_state="grounded",
            route_decision="fast",
            citations=[{"url": "https://example.org/a", "source_id": "s1"}],
            citations_verified=True,
        )
        == EpistemicCategory.PARAPHRASE.value
    )

    # Unverified general knowledge -> interpretation; abstained/safety/error -> None
    assert (
        classify_chat_epistemic_category(grounding_state="unverified", route_decision="fast")
        == EpistemicCategory.INTERPRETATION.value
    )
    for state in ("abstained", "safety_redirect", "system_error"):
        assert (
            classify_chat_epistemic_category(
                grounding_state=state, route_decision="first_person_abstain", citations=[fp_cit]
            )
            is None
        )
    assert (
        classify_chat_epistemic_category(
            grounding_state="grounded", route_decision="standard", citations=[fp_cit], blocked=True
        )
        is None
    )

    # Strict boolean checks: truthy strings like "false" must NOT promote fp_served/personalized,
    # and unverified first_person routes without fp_served=True must NOT claim verbatim_evidence.
    assert (
        classify_chat_epistemic_category(
            grounding_state="grounded",
            route_decision="standard",
            route_metadata={"fp_served": "false", "personalized": "false"},
            citations=[{"url": "https://example.org/a", "source_id": "s1"}],
            citations_verified=True,
        )
        == EpistemicCategory.PARAPHRASE.value
    )
    assert (
        classify_chat_epistemic_category(
            grounding_state="unverified",
            route_decision="first_person_bridge",
            route_metadata={"fp_served": False},
            citations=[fp_cit],
            citations_verified=False,
        )
        == EpistemicCategory.INTERPRETATION.value
    )


@pytest.mark.unit
def test_citation_epistemic_tagging_and_coercion():
    explicit = {"url": "https://example.org/c", "epistemic_category": "verified_correction"}
    verbatim = _clip_cit("ev-v", "vid22222222", "Be still.")
    personalized = {
        "url": "https://example.org/p",
        "is_verbatim": True,
        "personalized_for": True,
    }
    plain = {"url": "https://example.org/g", "title": "General"}

    assert classify_citation_epistemic_category(explicit) == "verified_correction"
    assert classify_citation_epistemic_category(verbatim) == "verbatim_evidence"
    assert classify_citation_epistemic_category(personalized) == "paraphrase"
    assert classify_citation_epistemic_category(plain) == "paraphrase"

    tagged = tag_citations_epistemic_category([explicit, verbatim, plain])
    assert [c["epistemic_category"] for c in tagged] == [
        "verified_correction",
        "verbatim_evidence",
        "paraphrase",
    ]

    coerced = _coerce_citations([explicit, verbatim, plain])
    assert [c["epistemic_category"] for c in coerced] == [
        "verified_correction",
        "verbatim_evidence",
        "paraphrase",
    ]
    for item in coerced:
        model = Citation(**item)
        assert model.epistemic_category == item["epistemic_category"]


@pytest.mark.unit
def test_orchestrator_stream_done_and_chat_engine_emit_epistemic_and_recovery(monkeypatch):
    monkeypatch.setattr(settings, "is_production", False)
    text = "Awareness ends division."
    cit = _clip_cit("ev-2", "vid33333333", text)

    async def _resolve(ids, corpus_id=None, **_scope):
        return {
            "ev-2": EvidenceCandidate(
                evidence_id="ev-2",
                source_id="src-vid33333333",
                source_type="video",
                source_title="Talk",
                source_url="https://www.youtube.com/watch?v=vid33333333&t=10s",
                teacher_id="preethaji",
                speaker_label="Sri Preethaji",
                speaker_verified=True,
                text=text,
                start_time=10.0,
                end_time=20.0,
                retrieval_source="qdrant",
                source_version="1",
                verification_status="human_verified",
                rights_status="licensed",
                content_hash=_sha(text),
            )
        }

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _resolve)
    recovery = {
        "active": True,
        "strategy_used": "teacher_parable",
        "concept": "awareness",
        "excluded_prior_evidence_ids": ["ev-1"],
        "feedback_prompt": "Did this alternative perspective make the idea clearer?",
    }
    pipeline_result = SimpleNamespace(
        final_answer="Awareness ends division.",
        intent="QUERY",
        meditation_step=0,
        evaluation_trace=None,
        retrieval_metadata=None,
        citations=[cit],
        blocked=False,
        block_reason=None,
        trace_id="trace-ep-1",
        latency_ms=12,
        model_used=None,
        model_provider=None,
        route_decision="first_person_bridge",
        query_tier="fast",
        cache_hit=False,
        proactive_serene_mind=None,
        faithfulness_score=None,
        hallucination_flag=False,
        verification={"passed": True, "citations_verified": True, "direct": True},
        citations_verified=True,
        orphan_citations_stripped=False,
        node_timings={},
        audio_url=None,
        kg_concept_nodes=[],
        daily_practice_card=None,
        live_logistics_events=[],
        answer_evidence=None,
        personalization_provenance=None,
        guidance_plan=None,
        release_manifest={"release_id": "r1"},
        provenance_context=None,
        follow_up_suggestions=[],
        relevancy_score=None,
        confidence_score=None,
        route_metadata={"fp_served": True, "comprehension_recovery": recovery},
        with_token_usage=lambda **kw: pipeline_result,
    )

    done_meta = _stream_done_metadata(pipeline_result)
    assert done_meta["epistemic_category"] == "verbatim_evidence"
    assert done_meta["comprehension_recovery"] == recovery
    assert done_meta["citations"][0]["epistemic_category"] == "verbatim_evidence"

    async def _run_orchestrate_and_engine():
        container = SimpleNamespace(telemetry_sink=MagicMock())
        orch = ChatRequestOrchestrator(container)
        orch.coordinator = SimpleNamespace(execute=AsyncMock(return_value=pipeline_result))
        req = MagicMock()
        req.headers.get.return_value = None
        body = ChatRequest(messages=[], user_message="I am confused, explain differently")
        resp = await orch.orchestrate(
            req, body, BackgroundTasks(), user={"id": "anonymous"}, job_id=None
        )
        assert isinstance(resp, ChatResponse)
        assert resp.epistemic_category == "verbatim_evidence"
        assert resp.comprehension_recovery == recovery
        assert resp.citations[0].epistemic_category == "verbatim_evidence"

        engine = ChatEngine(container)
        engine._coordinator = SimpleNamespace(execute=AsyncMock(return_value=pipeline_result))
        batch_res = await engine.chat_advanced(body, user={"id": "anonymous"})
        assert batch_res.epistemic_category == "verbatim_evidence"
        assert batch_res.comprehension_recovery == recovery
        assert batch_res.citations[0]["epistemic_category"] == "verbatim_evidence"

        async def _stream_exec(**kw):
            return pipeline_result

        engine._stream_coordinator = SimpleNamespace(
            coordinator=SimpleNamespace(execute=AsyncMock(side_effect=_stream_exec))
        )
        chunks = [c async for c in engine.chat_advanced_stream(body, user={"id": "anonymous"})]
        final_chunks = [c for c in chunks if c.is_final]
        assert len(final_chunks) == 1
        assert final_chunks[0].epistemic_category == "verbatim_evidence"
        assert final_chunks[0].comprehension_recovery == recovery
        assert final_chunks[0].citations[0]["epistemic_category"] == "verbatim_evidence"

    asyncio.run(_run_orchestrate_and_engine())


@pytest.mark.unit
def test_first_person_query_route_returns_epistemic_category(monkeypatch):
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)
    from app.api.first_person import _pipeline

    _pipeline.cache_clear()
    text = "Love is a state within you."
    mock_embedding = MagicMock()
    mock_embedding.encode_single_full_async = AsyncMock(
        return_value={"dense": [0.1] * 1024, "sparse": {}}
    )

    class _PassRail:
        async def check_output(self, _text):
            return {"blocked": False, "reason": None}

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    test_client = TestClient(app)
    test_client.headers["X-Session-Id"] = "anon:epistemic-test"
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline_cls.return_value.execute.return_value = FirstPersonPipelineResult(
                answer_text=text,
                citations=[
                    {
                        "point_id": "p1",
                        "video_id": "v1",
                        "start_ms": 1000,
                        "end_ms": 9000,
                        "speaker": "Sri Preethaji",
                        "speaker_verified": True,
                        "is_verbatim": True,
                        "verbatim_text": text,
                    }
                ],
                status="success",
                is_direct_answer=True,
                latency_ms=5.0,
            )
            served = test_client.post("/api/first-person/query", json={"query": "What is love?"})
            assert served.status_code == 200
            assert served.json()["epistemic_category"] == "verbatim_evidence"
            assert served.json()["citations"][0]["epistemic_category"] == "verbatim_evidence"

            mock_pipeline_cls.return_value.execute.return_value = FirstPersonPipelineResult(
                answer_text="No verified first-person discourse found for this question.",
                citations=[],
                status="abstained",
                is_direct_answer=False,
                latency_ms=5.0,
            )
            abstained = test_client.post("/api/first-person/query", json={"query": "What is love?"})
            assert abstained.status_code == 200
            assert abstained.json()["epistemic_category"] is None
    finally:
        app.dependency_overrides.pop(get_container_async, None)
        _pipeline.cache_clear()


# ---------------------------------------------------------------------------
# 2. Multi-turn ComprehensionRecoveryService runtime wiring tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_prepare_comprehension_recovery_anon_and_incognito_in_session(monkeypatch):
    monkeypatch.setattr(settings, "seeker_comprehension_recovery_enabled", True)
    ctx = SimpleNamespace(
        user_id="anonymous",
        incognito=True,
        is_benchmark=False,
        user_msg="I didn't understand that, can you explain differently?",
        conversation_history=[
            {
                "role": "assistant",
                "content": "Prior quote",
                "citations": [{"evidence_id": "ev-prior-1", "clip_id": "clip-1"}],
                "comprehension_recovery": {
                    "strategy_used": "teacher_parable",
                    "concept": "suffering",
                },
            }
        ],
        state={"user_profile": SimpleNamespace(spiritual_level="beginner")},
    )
    outbox = MagicMock()
    outbox.active_consent = AsyncMock(
        side_effect=AssertionError("must not read consent when incognito")
    )
    container = SimpleNamespace(memory_outbox=outbox, supabase_client=MagicMock())

    rec = asyncio.run(consent.prepare_comprehension_recovery_context(ctx, container))
    assert rec["active"] is True
    assert rec["strategy_used"] == "simpler_language"
    assert rec["concept"] == "suffering"
    assert "ev-prior-1" in rec["excluded_prior_evidence_ids"]
    assert "clip-1" in rec["excluded_prior_evidence_ids"]
    assert rec["feedback_prompt"]
    container.supabase_client.table.assert_not_called()


@pytest.mark.unit
def test_bridge_wires_comprehension_recovery_excludes_prior_and_preserves_verbatim(monkeypatch):
    TenantContext.set("oneness")
    try:
        monkeypatch.setattr(settings, "first_person_chat_bridge_enabled", True)
        monkeypatch.setattr(settings, "first_person_route_enabled", True)
        monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
        monkeypatch.setattr(settings, "first_person_llm_fallback_enabled", False)
        monkeypatch.setattr(settings, "seeker_comprehension_recovery_enabled", True)
        monkeypatch.setattr(settings, "first_person_server_seen_clips_enabled", False)
        monkeypatch.setattr(settings, "memory_write", False)
        monkeypatch.setattr(
            bridge_module,
            "source_is_authoritatively_licensed",
            lambda **kwargs: kwargs.get("domain_rights_status") == "licensed",
        )

        alt_text = "To observe anger without naming it is to watch a passing cloud in silence."
        alt_cit = _clip_cit("ev-alt-2", "vidalt00002", alt_text, concept="anger")

        async def _resolve(ids, corpus_id=None, **_scope):
            return {
                "ev-alt-2": EvidenceCandidate(
                    evidence_id="ev-alt-2",
                    source_id="src-vidalt00002",
                    source_type="video",
                    source_title="Talk",
                    source_url="https://www.youtube.com/watch?v=vidalt00002&t=10s",
                    teacher_id="preethaji",
                    speaker_label="Sri Preethaji",
                    speaker_verified=True,
                    text=alt_text,
                    start_time=10.0,
                    end_time=20.0,
                    retrieval_source="qdrant",
                    source_version="1",
                    verification_status="human_verified",
                    rights_status="licensed",
                    content_hash=_sha(alt_text),
                )
            }

        monkeypatch.setattr(chat_evidence, "resolve_active_candidates", _resolve)
        captured: dict = {}

        def _fake_execute(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                answer_text=alt_text,
                citations=[alt_cit],
                status="success",
                is_direct_answer=True,
                latency_ms=15.0,
                cached=False,
                error=None,
                detected_concepts=["anger"],
                editorial_set=None,
            )

        monkeypatch.setattr(
            bridge_module, "_fp_pipeline", lambda _c: SimpleNamespace(execute=_fake_execute)
        )

        supabase_client = MagicMock()
        prior_query = supabase_client.table.return_value.select.return_value
        prior_query.eq.return_value = prior_query
        prior_query.order.return_value = prior_query
        prior_query.limit.return_value = prior_query
        prior_query.execute.return_value = SimpleNamespace(
            data=[
                {
                    "evidence_id": "ev-db-prior",
                    "strategy_used": "explicit_feedback",
                    "concept_name": "anger",
                    "signal_type": "needs_example",
                },
                {
                    "evidence_id": "ev-auto-served",
                    "strategy_used": "teacher_parable",
                    "concept_name": "anger",
                    "signal_type": "confused",
                },
            ]
        )

        outbox = SimpleNamespace(active_consent=AsyncMock(return_value={"id": "receipt-42"}))
        container = MagicMock()
        container.memory_outbox = outbox
        container.supabase_client = supabase_client
        container.redis_client = None
        container.serene_mind = None
        container.translation = None
        container.guardrails = SimpleNamespace(
            check_output=AsyncMock(return_value={"blocked": False, "reason": None})
        )
        container.embedding = SimpleNamespace(
            encode_single_full_async=AsyncMock(
                return_value={"dense": [0.0] * int(settings.embedding_dimension), "sparse": {}}
            )
        )

        ctx = PipelineContext(
            container=container,
            coordinator=MagicMock(),
            request=MagicMock(),
            user_msg="I am confused, explain differently",
            user_id="11111111-1111-1111-1111-111111111111",
            preferred_lang="en",
            trace_id="trace-recovery-1",
            start_time=time.time(),
            chat_body_messages=[
                {
                    "role": "assistant",
                    "content": "Prior teaching",
                    "citations": [{"evidence_id": "ev-session-1"}],
                }
            ],
            state={"user_msg_en": "I am confused, explain differently"},
        )

        result = asyncio.run(FirstPersonBridgeStage().run(ctx))
        assert result is not None
        assert result.final_answer == alt_text  # invariant 1: verbatim quote only
        assert captured["cache_bypass"] is True
        assert set(captured["memory_signals"]["deprioritize_evidence_ids"]) >= {
            "ev-session-1",
            "ev-db-prior",
        }
        assert "ev-auto-served" not in captured["memory_signals"]["deprioritize_evidence_ids"]
        assert set(captured["memory_signals"]["exclude_evidence_ids"]) >= {
            "ev-session-1",
            "ev-db-prior",
        }
        assert "ev-auto-served" not in captured["memory_signals"]["exclude_evidence_ids"]

        rec_meta = result.route_metadata["comprehension_recovery"]
        assert rec_meta["active"] is True
        assert rec_meta["strategy_used"] == "simpler_language"
        assert rec_meta["concept"] == "anger"
        assert "ev-session-1" in rec_meta["excluded_prior_evidence_ids"]
        assert "ev-db-prior" in rec_meta["excluded_prior_evidence_ids"]

        # Verify persisted signal carried strategy_used & concept and zero raw question text
        insert_row = supabase_client.table.return_value.insert.call_args.args[0]
        assert insert_row["strategy_used"] == "simpler_language"
        assert insert_row["concept_name"] == "anger"
        assert "confused" not in insert_row["concept_name"]

        # Verify wire projection via _stream_done_metadata
        wire = _stream_done_metadata(result)
        assert wire["epistemic_category"] == "verbatim_evidence"
        assert wire["comprehension_recovery"] == rec_meta
    finally:
        TenantContext.reset()


def test_chat_v2_endpoint_forwards_epistemic_category_and_comprehension_recovery(monkeypatch):
    from fastapi import BackgroundTasks

    from app.api import chat as chat_api
    from app.chat_engine import ChatEngine, ChatResult
    from app.schemas import ChatRequest

    fake_result = ChatResult()
    fake_result.final_answer = "Gentle breathing observation."
    fake_result.intent = "QUERY"
    fake_result.citations = []
    fake_result.citations_verified = False
    fake_result.orphan_citations_stripped = 0
    fake_result.epistemic_category = "paraphrase"
    fake_result.comprehension_recovery = {
        "active": True,
        "strategy_used": "simpler_language",
        "concept": "breathing",
        "excluded_prior_evidence_ids": [],
    }

    monkeypatch.setattr(ChatEngine, "chat_advanced", AsyncMock(return_value=fake_result))
    monkeypatch.setattr(
        chat_api,
        "_enforce_anon_quota",
        AsyncMock(return_value=SimpleNamespace(quota_exceeded=False)),
    )
    monkeypatch.setattr(chat_api, "_charge_anon_quota", AsyncMock())
    monkeypatch.setattr(chat_api, "_release_anon_quota", AsyncMock())
    container = MagicMock()
    container.memory_outbox = None
    container.redis_client = None

    req = MagicMock()
    req.headers = {}
    body = ChatRequest(
        messages=[{"role": "user", "content": "Explain differently please"}],
        user_message="Explain differently please",
    )
    user = {"id": "11111111-1111-1111-1111-111111111111"}

    fn = getattr(chat_api.chat_v2_endpoint, "__wrapped__", chat_api.chat_v2_endpoint)
    for _ in range(5):
        if hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
    resp = asyncio.run(
        fn(
            request=req,
            chat_body=body,
            background_tasks=BackgroundTasks(),
            user=user,
            container=container,
        )
    )
    assert resp.epistemic_category == "paraphrase"
    assert resp.comprehension_recovery == fake_result.comprehension_recovery
