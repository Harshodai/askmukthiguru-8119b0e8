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


@pytest.mark.parametrize(
    "rail_outcome", ["pass", "blocked", "unavailable", "withdrawn", "empty", "indeterminate"]
)
def test_first_person_route_projects_current_related_clip_without_internal_fields(
    monkeypatch, rail_outcome
):
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    quote = "A related source excerpt."
    from services.first_person_pipeline import _related_clips_for

    monkeypatch.setattr(settings, "first_person_abstain_related_clips_enabled", True)
    related = _related_clips_for(
        [_clip_payload("ev-related-current", "vid-related-current", quote)]
    )[0]
    related["text_snippet"] = "divergent unverified snippet"
    related["private_payload"] = "must not be exposed"
    active = {"ev-related-current": _candidate("ev-related-current", "vid-related-current", quote)}
    monkeypatch.setattr(
        chat_evidence, "resolve_active_candidates", AsyncMock(side_effect=lambda *_a, **_k: active)
    )
    screened = []

    async def check_output(text):
        screened.append(text)
        if rail_outcome == "withdrawn":
            active.clear()
        if rail_outcome == "unavailable":
            raise RuntimeError("rail unavailable")
        if rail_outcome == "empty":
            return {}
        if rail_outcome == "indeterminate":
            return {"blocked": None}
        return {"blocked": rail_outcome == "blocked"}

    container = SimpleNamespace(
        embedding=SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
        ),
        guardrails=SimpleNamespace(check_output=check_output),
    )
    monkeypatch.setitem(app.dependency_overrides, get_container_async, lambda: container)
    with patch("app.api.first_person._pipeline") as pipeline:
        pipeline.return_value.execute.return_value = FirstPersonPipelineResult(
            answer_text="No verified first-person discourse found for this question.",
            citations=[],
            related_clips=[related],
            related_clips_heading="Related teaching",
            status="abstained",
            is_direct_answer=False,
            latency_ms=12.0,
        )
        response = TestClient(app).post(
            "/api/first-person/query",
            json={"query": "What is awareness?"},
            headers={"X-Session-Id": "anon:current-related"},
        )
    assert response.status_code == 200
    body = response.json()
    assert screened == [quote]
    assert "divergent unverified snippet" not in response.text
    if rail_outcome != "pass":
        assert body["related_clips"] == []
        assert body["related_clips_heading"] is None
        return
    assert body["related_clips_heading"] == "Related teaching"
    assert len(body["related_clips"]) == 1
    assert body["related_clips"][0]["evidence_id"] == "ev-related-current"
    assert body["related_clips"][0]["text_snippet"] == quote
    assert "private_payload" not in body["related_clips"][0]
    assert "must not be exposed" not in response.text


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


@pytest.mark.parametrize("withdrawal_point", ["output_rail", "token_record"])
def test_first_person_route_withholds_clip_withdrawn_during_output_rail(
    monkeypatch, withdrawal_point
):
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    quote = "Witnessing awareness opens space between thoughts."
    clip = _clip_payload("ev-rail", "vid-rail", quote)
    active = {"ev-rail": _candidate("ev-rail", "vid-rail", quote)}
    monkeypatch.setattr(
        chat_evidence, "resolve_active_candidates", AsyncMock(side_effect=lambda *_a, **_k: active)
    )

    async def check_output(_text):
        if withdrawal_point == "output_rail":
            active.clear()
        return {"blocked": False}

    def record(**_kwargs):
        if withdrawal_point == "token_record":
            active.clear()

    tracker = SimpleNamespace(
        is_user_over_budget=lambda _user: False, record=MagicMock(side_effect=record)
    )
    monkeypatch.setattr("app.api.first_person.get_cost_tracker", lambda: tracker)

    container = SimpleNamespace(
        embedding=SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
        ),
        guardrails=SimpleNamespace(check_output=check_output),
    )
    monkeypatch.setitem(app.dependency_overrides, get_container_async, lambda: container)
    with patch("app.api.first_person._pipeline") as pipeline:

        def execute(*_args, **_kwargs):
            from services.cost_tracker import token_accumulator_var

            token_accumulator_var.get().tokens_in = 1
            return FirstPersonPipelineResult(
                answer_text=quote,
                citations=[clip],
                status="success",
                is_direct_answer=True,
                latency_ms=12.0,
            )

        pipeline.return_value.execute = MagicMock(side_effect=execute)
        response = TestClient(app).post(
            "/api/first-person/query",
            json={"query": "What is awareness?"},
            headers={"X-Session-Id": "anon:parity-rail"},
        )
    assert response.status_code == 200
    assert not active
    tracker.record.assert_called_once()
    assert response.json()["status"] == "abstained"
    assert response.json()["citations"] == []
    assert quote not in response.text


@pytest.mark.parametrize("withdrawn_id", ["ev-primary", "ev-related"])
def test_first_person_route_rechecks_primary_and_related_after_output_rail(
    monkeypatch, withdrawn_id
):
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    quote = "Witnessing awareness opens space between thoughts."
    related_text = "Notice a second moment of stillness."
    primary = _clip_payload("ev-primary", "vid-primary", quote)
    related = _clip_payload("ev-related", "vid-related", related_text)
    active = {
        "ev-primary": _candidate("ev-primary", "vid-primary", quote),
        "ev-related": _candidate("ev-related", "vid-related", related_text),
    }
    monkeypatch.setattr(
        chat_evidence, "resolve_active_candidates", AsyncMock(side_effect=lambda *_a, **_k: active)
    )

    async def check_output(_text):
        active.pop(withdrawn_id)
        return {"blocked": False}

    container = SimpleNamespace(
        embedding=SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
        ),
        guardrails=SimpleNamespace(check_output=check_output),
    )
    monkeypatch.setitem(app.dependency_overrides, get_container_async, lambda: container)
    with patch("app.api.first_person._pipeline") as pipeline:
        pipeline.return_value.execute.return_value = FirstPersonPipelineResult(
            answer_text=quote,
            citations=[primary],
            related_clips=[related],
            related_clips_heading="Related teaching",
            audio_playback_clip=primary,
            audio_playback_clips=[primary],
            practice_recommendation={"title": "Practice"},
            status="success",
            is_direct_answer=True,
            latency_ms=12.0,
        )
        response = TestClient(app).post(
            "/api/first-person/query",
            json={"query": "What is awareness?"},
            headers={"X-Session-Id": f"anon:parity-{withdrawn_id}"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body.get("related_clips") in (None, [])
    assert body["related_clips_heading"] is None
    assert related_text not in response.text
    if withdrawn_id == "ev-related":
        assert body["status"] == "success"
        assert body["answer_text"] == quote
        assert body["citations"][0]["evidence_id"] == "ev-primary"
    else:
        assert body["status"] == "abstained"
        assert body["citations"] == []
        assert body["audio_playback_clip"] is None
        assert body["audio_playback_clips"] == []
        assert body["practice_recommendation"] is None
        assert body["editorial_set"] is None
        assert quote not in response.text


@pytest.mark.asyncio
async def test_bridge_blocks_post_output_validation_withdrawal_before_side_effects(monkeypatch):
    """A withdrawal occurring after output validation abstains before memory/seen side effects."""
    from app.pipeline.stages.context import PipelineContext
    from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage

    text = "Notice the movement of thought without resistance."
    clip = _clip_payload("ev-race", "vid-race", text)
    cand = _candidate("ev-race", "vid-race", text)
    withdrawn = False

    async def _resolve(_ids, **_kwargs):
        return {} if withdrawn else {"ev-race": cand}

    resolve_mock = AsyncMock(side_effect=_resolve)
    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", resolve_mock)
    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge.source_is_authoritatively_licensed",
        lambda **_kwargs: True,
    )
    monkeypatch.setattr(settings, "first_person_chat_bridge_enabled", True)
    monkeypatch.setattr(settings, "first_person_primary_mode", True)
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)

    class _PassRail:
        async def check_output(self, _txt):
            nonlocal withdrawn
            withdrawn = True
            return {"blocked": False}

    class _FakeContainer:
        embedding = SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1] * 1024, "sparse": {}})
        )
        guardrails = _PassRail()
        redis_client = None

    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge._fp_pipeline",
        lambda _c: SimpleNamespace(),
    )
    monkeypatch.setattr(
        "services.first_person_pipeline.serve_first_person",
        AsyncMock(
            return_value=FirstPersonPipelineResult(
                answer_text=text,
                citations=[clip],
                status="success",
                is_direct_answer=True,
                cached=False,
                latency_ms=10.0,
            )
        ),
    )
    dispatched = []
    monkeypatch.setattr(
        "app.pipeline.stages.first_person_bridge._dispatch_fp_memory",
        lambda *args, **kwargs: dispatched.append((args, kwargs)),
    )

    ctx = PipelineContext(
        container=_FakeContainer(),
        coordinator=SimpleNamespace(),
        request=SimpleNamespace(),
        user_msg="How do I watch thought without fighting it?",
        trace_id="trace-post-output-withdrawal",
        user={"id": "user-1", "app_metadata": {"tenant_id": "oneness"}},
    )
    with TenantContext.scope("oneness"):
        res = await FirstPersonBridgeStage().run(ctx)

    assert res is not None
    assert res.citations == []
    assert res.route_metadata["abstain_reason"] == "canonical_evidence_unavailable"
    assert dispatched == []
    assert resolve_mock.await_count >= 2

    # pipeline_evidence_current also enforces strict verbatim checks for fp_served results
    fp_res = SimpleNamespace(
        citations=[clip],
        intent="QUERY",
        verification={"passed": True},
        route_metadata={"fp_served": True, "related_clips": []},
    )
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(return_value={}),
    )
    assert await chat_evidence.pipeline_evidence_current(fp_res) is False


@pytest.mark.asyncio
async def test_citations_current_allows_pre_cutover_shadow_spans_until_governed_collection_set(
    monkeypatch,
):
    """Production with no CANONICAL_EVIDENCE_COLLECTION allows un-ID'd shadow spans,
    while any governed collection or explicit evidence_id still enforces DB lookup."""
    monkeypatch.setattr(settings, "is_production", True)
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", False)

    shadow_clip = {
        "point_id": "pt-shadow-1",
        "video_id": "vid-shadow",
        "speaker": "Sri Preethaji",
        "verbatim_text": "Awareness dissolves the conflict.",
    }
    assert await chat_evidence.citations_current([shadow_clip], verbatim=True) is True
    assert await chat_evidence.filter_current_verbatim_clips([shadow_clip]) == [shadow_clip]

    # Once CANONICAL_EVIDENCE_COLLECTION is provisioned, un-ID'd clips fail closed.
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_v1")
    assert await chat_evidence.citations_current([shadow_clip], verbatim=True) is False
    assert await chat_evidence.filter_current_verbatim_clips([shadow_clip]) == []

    # Even before provisioning, any citation carrying an evidence_id enforces DB lookup.
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(return_value={}),
    )
    governed_clip = {**shadow_clip, "evidence_id": "ev-123", "source_version": "1"}
    assert await chat_evidence.citations_current([governed_clip], verbatim=True) is False


def test_legacy_registry_outage_raises_for_honest_abstain(monkeypatch):
    """Live outage matrix 2026-12-04: PostgREST down must not read as 'no clip'.

    Real: the legacy serve-time gate and chat_evidence filter. Fixture: the
    registry lookup raises EvidenceGovernanceUnavailable. The gate raises
    CanonicalRegistryUnavailable, which _serve_from_legacy_store turns into an
    abstain with reason canonical_evidence_unavailable (system_unavailable).
    """
    from app.answer_contract import abstain_cause
    from services.evidence_governance import EvidenceGovernanceUnavailable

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
    monkeypatch.setattr(
        chat_evidence,
        "resolve_active_candidates",
        AsyncMock(side_effect=EvidenceGovernanceUnavailable("registry down")),
    )
    text = "Active licensed clip text that is long enough to clear quality gates cleanly."
    pipeline = FirstPersonPipeline(store=MagicMock(spec=FirstPersonStore))
    with TenantContext.scope("oneness"), pytest.raises(chat_evidence.CanonicalRegistryUnavailable):
        pipeline._verify_candidates(
            raw_clips=[_clip_payload("ev-active", "vid-a", text)],
            teacher_id="preethaji",
            query="stillness",
            retrieval_query="stillness",
        )
    # The abstain reason the caller emits is classified as an outage.
    assert (
        abstain_cause("abstained", "canonical_evidence_unavailable", None) == "system_unavailable"
    )
    # Default callers keep the old fail-closed [] (no behaviour change for them).
    assert (
        chat_evidence.filter_current_verbatim_clips_sync(
            [_clip_payload("ev-active", "vid-a", text)]
        )
        == []
    )
