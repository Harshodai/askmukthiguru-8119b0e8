"""Canonical evidence governance & cache-bypass parity across first-person serving paths."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_container_async
from app.main import app
from domain.evidence_contract import EvidenceCandidate
from domain.first_person_context import (
    BoundaryStatus,
    CompletenessStatus,
    ParentUnit,
    ProvenanceKind,
    SourceSpan,
    SpeakerRole,
    clip_text_hash,
    make_source_span_id,
)
from services import chat_evidence
from services.first_person_context_store import ParentContext
from services.first_person_pipeline import FirstPersonPipeline, FirstPersonPipelineResult
from services.first_person_store import FirstPersonStore
from services.tenant_context import TenantContext


def _candidate(eid: str, vid: str, text: str, *, verified: bool = True) -> EvidenceCandidate:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return EvidenceCandidate(
        evidence_id=eid,
        source_id=vid,
        source_url=f"https://www.youtube.com/watch?v={vid}",
        source_version="1",
        teacher_id="preethaji",
        speaker_verified=verified,
        text=text,
        content_hash=digest,
        start_time=10,
        end_time=20,
        retrieval_source="fixture",
        rights_status="licensed",
    )


def _clip_payload(eid: str, vid: str, text: str) -> dict:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "point_id": f"pt-{eid}",
        "evidence_id": eid,
        "source_version": "1",
        "video_id": vid,
        "source_url": f"https://www.youtube.com/watch?v={vid}",
        "url": f"https://www.youtube.com/watch?v={vid}&t=10s",
        "start_ms": 10000,
        "end_ms": 20000,
        "speaker": "Sri Preethaji",
        "teacher_id": "preethaji",
        "speaker_verified": True,
        "voice_verification_method": "human_listen_v1",
        "first_person_eligible": True,
        "is_verbatim": True,
        "rights_cleared": True,
        "domain_rights_status": "licensed",
        "verbatim_text": text,
        "transcript_hash": digest,
        "caption_status": "auto_transcript",
    }


def _make_span(span_tag: str, parent_id: str, eid: str, vid: str, text: str) -> SourceSpan:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    word_end = len(text.split())
    span_id = make_source_span_id(
        guru_id="preethaji",
        video_id=vid,
        corpus_version="fp-context-v1",
        word_start=0,
        word_end=word_end,
        transcript_hash=digest,
    )
    return SourceSpan(
        corpus_version="fp-context-v1",
        guru_id="preethaji",
        video_id=vid,
        source_asset_id=vid,
        source_span_id=span_id,
        parent_unit_id=parent_id,
        turn_id=f"turn-{span_tag}",
        turn_index=0,
        source_span_index=0,
        start_ms=10000,
        end_ms=20000,
        word_start=0,
        word_end=word_end,
        speaker_id="preethaji",
        speaker_role=SpeakerRole.GURU,
        speaker_verified=True,
        source_transcript_text=text,
        verbatim_text=text,
        transcript_hash=digest,
        source_text_hash=clip_text_hash(text),
        boundary_status=BoundaryStatus.VERIFIED,
        completeness_status=CompletenessStatus.COMPLETE,
        rights_cleared=True,
        domain_rights_status="licensed",
        caption_status="auto",
        provenance_kind=ProvenanceKind.SPEECH_TURN_SPAN,
        source_url=f"https://www.youtube.com/watch?v={vid}",
        evidence_id=eid,
        source_version="1",
    )


@pytest.mark.asyncio
async def test_serve_first_person_with_current_evidence_bypasses_stale_cache(monkeypatch):
    """Cached hit referencing a withdrawn clip re-runs live retrieval with cache_bypass=True."""
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    t1 = "Inner stillness dissolves unnecessary resistance."
    t2 = "Witnessing awareness opens space between thoughts."
    active = _candidate("ev-2", "vid2", t2)
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(side_effect=[{}, {"ev-2": active}]),
    )
    calls: list[bool] = []

    async def fake_serve(_pipeline, **kwargs):
        calls.append(bool(kwargs.get("cache_bypass")))
        if len(calls) == 1:
            return FirstPersonPipelineResult(
                answer_text=t1,
                citations=[_clip_payload("ev-1", "vid1", t1)],
                status="success",
                is_direct_answer=True,
                latency_ms=8.0,
                cached=True,
            )
        return FirstPersonPipelineResult(
            answer_text=t2,
            citations=[_clip_payload("ev-2", "vid2", t2)],
            status="success",
            is_direct_answer=True,
            latency_ms=11.0,
            cached=False,
        )

    res = await chat_evidence.serve_first_person_with_current_evidence(
        fake_serve, SimpleNamespace(), query="How to be still?", cache_bypass=False
    )
    assert calls == [False, True]
    assert res.citations[0]["evidence_id"] == "ev-2"
    assert res.answer_text == t2


def test_legacy_verify_candidates_excludes_withdrawn_evidence(monkeypatch):
    """Withdrawn canonical top clip is filtered out so licensed fallback clip survives."""
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(
        "services.first_person_pipeline._passes_integrity_gate", lambda *a, **k: True
    )
    monkeypatch.setattr(
        "services.first_person_pipeline._passes_content_quality_gate", lambda *a, **k: True
    )
    monkeypatch.setattr(
        "services.qdrant.indexer.resolve_source_rights_status", lambda *a, **k: "licensed"
    )
    t1 = "Withdrawn clip text that is long enough to clear quality gates cleanly."
    t2 = "Active licensed clip text that is long enough to clear quality gates cleanly."
    active = _candidate("ev-active", "vid-a", t2)
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(return_value={"ev-active": active}),
    )

    store = MagicMock(spec=FirstPersonStore)
    pipeline = FirstPersonPipeline(store=store)
    raw_clips = [
        _clip_payload("ev-withdrawn", "vid-w", t1),
        _clip_payload("ev-active", "vid-a", t2),
    ]
    with TenantContext.scope("oneness"):
        kept, n_quarantined, _ms = pipeline._verify_candidates(
            raw_clips=raw_clips,
            teacher_id="preethaji",
            query="stillness",
            retrieval_query="stillness",
        )
    assert [c["evidence_id"] for c in kept] == ["ev-active"]
    assert n_quarantined >= 1


@pytest.mark.asyncio
async def test_context_harness_skips_withdrawn_parent_before_scoring(monkeypatch):
    """Context harness filters withdrawn canonical parents before invoking relevance scoring."""
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_terminal_enabled", True)
    monkeypatch.setattr(settings, "first_person_answerability_check_enabled", False)
    monkeypatch.setattr(settings, "first_person_relevance_gate_enabled", True)
    monkeypatch.setattr(settings, "first_person_memgraph_sizing_enabled", False)
    monkeypatch.setattr(
        "services.first_person_pipeline._passes_integrity_gate", lambda *a, **k: True
    )
    monkeypatch.setattr(
        "services.first_person_pipeline._passes_content_quality_gate", lambda *a, **k: True
    )
    monkeypatch.setattr(
        "services.qdrant.indexer.resolve_source_rights_status", lambda *a, **k: "licensed"
    )

    t1 = "Withdrawn discourse span that must not score or serve when revoked in Postgres."
    t2 = "Active licensed discourse span that should win cleanly after parent fallback."

    span1 = _make_span("span-1", "parent-1", "ev-withdrawn", "vid1", t1)
    span2 = _make_span("span-2", "parent-2", "ev-active", "vid2", t2)
    p1 = ParentContext(
        parent=ParentUnit(
            corpus_version="fp-context-v1",
            guru_id="preethaji",
            video_id="vid1",
            parent_unit_id="parent-1",
            ordered_source_span_ids=(span1.source_span_id,),
            start_ms=10000,
            end_ms=20000,
            parent_text_hash=clip_text_hash(t1),
            speaker_ids=("preethaji",),
            speaker_continuity=True,
            boundary_status=BoundaryStatus.VERIFIED,
            completeness_status=CompletenessStatus.COMPLETE,
        ),
        spans=[span1],
        hit_span_ids={span1.source_span_id},
        score=0.95,
    )
    p2 = ParentContext(
        parent=ParentUnit(
            corpus_version="fp-context-v1",
            guru_id="preethaji",
            video_id="vid2",
            parent_unit_id="parent-2",
            ordered_source_span_ids=(span2.source_span_id,),
            start_ms=10000,
            end_ms=20000,
            parent_text_hash=clip_text_hash(t2),
            speaker_ids=("preethaji",),
            speaker_continuity=True,
            boundary_status=BoundaryStatus.VERIFIED,
            completeness_status=CompletenessStatus.COMPLETE,
        ),
        spans=[span2],
        hit_span_ids={span2.source_span_id},
        score=0.90,
    )
    ctx_store = MagicMock()
    ctx_store.retrieve.return_value = [p1, p2]
    ctx_store.dense_vectors_for_spans.return_value = {}

    active_cand = _candidate("ev-active", "vid2", t2)
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(side_effect=[{}, {"ev-active": active_cand}]),
    )
    scorer_inputs: list[str] = []

    def fake_relevance_select(_q, cands, *_args, **_kwargs):
        scorer_inputs.extend(c.get("verbatim_text", "") for c in cands)
        return (0, 3, [3])

    monkeypatch.setattr("services.first_person_pipeline._relevance_select", fake_relevance_select)
    store = SimpleNamespace(collection="fixture_legacy", points_servable=lambda *_a, **_k: True)
    pipeline = FirstPersonPipeline(
        store=store, context_store=ctx_store, llm_service=SimpleNamespace()
    )

    with TenantContext.scope("oneness"):
        res = await pipeline.aexecute(
            query="What is awareness?",
            query_dense_vector=[0.1, 0.2],
            teacher_id="preethaji",
            cache_bypass=True,
        )
    assert res.status in ("success", "weak_match")
    assert res.citations[0]["evidence_id"] == "ev-active"
    assert t1 not in scorer_inputs
    assert scorer_inputs == [t2]


def test_first_person_route_strips_withdrawn_related_clips(monkeypatch):
    """Abstained /api/first-person/query responses drop withdrawn related_clips."""
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)

    t1 = "Withdrawn related excerpt."
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(return_value={}),
    )

    class _PassRail:
        async def check_output(self, _text):
            return {"blocked": False}

    class _FakeContainer:
        embedding = SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
        )
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline_cls.return_value.execute.return_value = FirstPersonPipelineResult(
                answer_text="No verified first-person discourse found for this question.",
                citations=[],
                related_clips=[_clip_payload("ev-withdrawn", "vid-w", t1)],
                status="abstained",
                is_direct_answer=False,
                latency_ms=12.0,
            )
            client = TestClient(app)
            resp = client.post(
                "/api/first-person/query",
                json={"query": "What is awareness?"},
                headers={"X-Session-Id": "anon:parity-test"},
            )
        assert resp.status_code == 200
        assert resp.json().get("related_clips") in (None, [])
    finally:
        app.dependency_overrides.clear()
