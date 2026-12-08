"""Regression tests for source-verified breath teaching and truthful graph status."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config import settings


def _citation(text: str, **overrides) -> dict:
    citation = {
        "video_id": "video123",
        "start_ms": 12000,
        "end_ms": 26000,
        "verbatim_text": text,
        "transcript_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "is_verbatim": True,
        "speaker": "Sri Krishnaji",
        "speaker_verified": False,
        "channel": "unknown-source",
        "source_url": "https://www.youtube.com/watch?v=video123&t=12s",
    }
    citation.update(overrides)
    return citation


@pytest.mark.asyncio
async def test_breath_teaching_uses_verified_clip_and_never_generates_fallback(monkeypatch):
    from app.api import chat as chat_api
    from app.api import first_person as first_person_api

    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_collection", "first_person_test")

    quote = "Breathe gently and let the exhale soften the body."
    pipeline_result = SimpleNamespace(
        status="weak_match",
        is_direct_answer=False,
        citations=[_citation(quote)],
        latency_ms=5.0,
    )
    pipeline = MagicMock()
    pipeline.execute.side_effect = [
        pipeline_result,
        SimpleNamespace(status="abstained", is_direct_answer=False, citations=[], latency_ms=2.0),
        SimpleNamespace(
            status="success",
            is_direct_answer=True,
            citations=[_citation(quote, evidence_id="withdrawn-passage")],
            latency_ms=2.0,
        ),
    ]
    monkeypatch.setattr(first_person_api, "_pipeline", lambda *args, **kwargs: pipeline)
    monkeypatch.setattr(first_person_api, "_english_query", AsyncMock(side_effect=lambda q, c: q))
    monkeypatch.setattr(first_person_api, "_output_rail_passes", AsyncMock(return_value=True))

    embedding = SimpleNamespace(
        encode_single_full_async=AsyncMock(return_value={"dense": [0.1, 0.2], "sparse": {}})
    )
    container = SimpleNamespace(
        embedding=embedding,
        serene_mind=None,
        openrouter=None,
        nim=None,
        ollama=None,
    )
    request = MagicMock()
    handler = getattr(chat_api.get_breath_teaching, "__wrapped__", chat_api.get_breath_teaching)

    response = await handler(request, "serene_mind", {"id": "user-1"}, container)

    assert quote in response["teaching"]
    # The related label is a UI affordance carried in metadata, never answer text
    # (plan T2a, 2026-10-27): the body is the verbatim clip only.
    assert "Related, not a direct answer" not in response["teaching"]
    assert response["is_direct_answer"] is False
    assert response["verification_method"] == "first_person_related_clip_gate"
    # The name is not promoted when this clip has no verified-speaker flag.
    assert "Sri Krishnaji" not in response["teaching"]
    assert "unverified clip" in response["teaching"]
    pipeline.execute.assert_called_once()
    assert pipeline.execute.call_args.kwargs["max_clips"] == 1
    assert pipeline.execute.call_args.kwargs["cache_bypass"] is False

    # Reuse the pipeline-owned exact cache: its hit path rechecks clip integrity,
    # speaker eligibility, and current point servability before returning a quote.
    # The route must not layer a second response cache over that contract.
    with pytest.raises(HTTPException) as exc:
        await handler(request, "serene_mind", {"id": "user-1"}, container)
    assert exc.value.status_code == 503
    assert pipeline.execute.call_count == 2
    assert embedding.encode_single_full_async.await_count == 2

    resolve = AsyncMock(return_value={})
    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", resolve)
    with pytest.raises(HTTPException) as exc:
        await handler(request, "serene_mind", {"id": "user-1"}, container)
    assert exc.value.status_code == 503
    resolve.assert_awaited_once_with(
        ["withdrawn-passage"],
        tenant_id=settings.default_tenant_id,
        corpus_id=settings.default_corpus_id,
        require_explicit_scope=True,
    )


@pytest.mark.asyncio
async def test_breath_teaching_rejects_missing_or_invalid_evidence(monkeypatch):
    from app.api import chat as chat_api
    from app.api import first_person as first_person_api

    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_collection", "first_person_test")

    pipeline = MagicMock()
    pipeline.execute.return_value = SimpleNamespace(
        status="abstained", is_direct_answer=False, citations=[], latency_ms=2.0
    )
    monkeypatch.setattr(first_person_api, "_pipeline", lambda *args, **kwargs: pipeline)
    monkeypatch.setattr(first_person_api, "_english_query", AsyncMock(side_effect=lambda q, c: q))
    embedding = SimpleNamespace(
        encode_single_full_async=AsyncMock(return_value={"dense": [0.1], "sparse": {}})
    )
    container = SimpleNamespace(
        embedding=embedding, serene_mind=None, openrouter=None, nim=None, ollama=None
    )
    handler = getattr(chat_api.get_breath_teaching, "__wrapped__", chat_api.get_breath_teaching)

    with pytest.raises(HTTPException) as exc:
        await handler(MagicMock(), "box", {"id": "user-1"}, container)

    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_breath_teaching_rejects_unknown_technique(monkeypatch):
    from app.api import chat as chat_api

    handler = getattr(chat_api.get_breath_teaching, "__wrapped__", chat_api.get_breath_teaching)
    with pytest.raises(HTTPException) as exc:
        await handler(MagicMock(), "arbitrary-fallback", {"id": "user-1"}, SimpleNamespace())
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_concept_graph_does_not_return_mock_nodes_when_unconfigured(monkeypatch):
    from app.api import chat as chat_api

    monkeypatch.setattr(settings, "neo4j_uri", "")
    with pytest.raises(HTTPException) as exc:
        await chat_api.get_concept_graph(
            container=SimpleNamespace(),
            user={"id": "admin-1", "is_superuser": True, "aal": "aal2"},
        )
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_concept_graph_returns_unavailable_when_driver_is_down(monkeypatch):
    from app.api import chat as chat_api

    monkeypatch.setattr(settings, "neo4j_uri", "bolt://graph.example:7687")
    with pytest.raises(HTTPException) as exc:
        await chat_api.get_concept_graph(
            container=SimpleNamespace(neo4j_driver=None),
            user={"id": "admin-1", "is_superuser": True, "aal": "aal2"},
        )
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_breath_teaching_withdrawal_during_output_rail_returns_503_with_zero_quote(
    monkeypatch,
):
    """Astra #4: withdrawing evidence during awaited _output_rail_passes must fail closed (503)."""
    from app.api import chat as chat_api
    from app.api import first_person as first_person_api
    from domain.evidence_contract import EvidenceCandidate

    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_collection", "first_person_test")
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")

    quote = "Rest in silent awareness and let the breath return naturally."
    cit = _citation(
        quote,
        evidence_id="ev-breath-race",
        source_id="src-breath-race",
        tenant_id="tenant-breath",
        corpus_id="corpus-breath",
        speaker_verified=True,
        speaker="Sri Krishnaji",
        teacher_id="krishnaji",
        source_version="1",
        source_url="https://www.youtube.com/watch?v=video123",
    )
    active = {
        "ev-breath-race": EvidenceCandidate(
            evidence_id="ev-breath-race",
            source_id="src-breath-race",
            source_type="video",
            source_url="https://www.youtube.com/watch?v=video123",
            teacher_id="krishnaji",
            speaker_verified=True,
            text=quote,
            start_time=12.0,
            end_time=26.0,
            retrieval_source="canonical_registry",
            source_version="1",
            verification_status="human_verified",
            rights_status="licensed",
            content_hash=cit["transcript_hash"],
            provenance={"tenant_id": "tenant-breath", "corpus_id": "corpus-breath"},
        )
    }
    seen_scopes: list[tuple[str | None, str | None]] = []

    async def _resolve(ids, *, tenant_id=None, corpus_id=None, require_explicit_scope=False):
        seen_scopes.append((tenant_id, corpus_id))
        assert require_explicit_scope is True
        return {eid: active[eid] for eid in ids if eid in active}

    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", _resolve)

    pipeline = MagicMock()
    pipeline.execute.return_value = SimpleNamespace(
        status="success",
        is_direct_answer=True,
        citations=[cit],
        latency_ms=3.0,
    )
    monkeypatch.setattr(first_person_api, "_pipeline", lambda *args, **kwargs: pipeline)
    monkeypatch.setattr(first_person_api, "_english_query", AsyncMock(side_effect=lambda q, c: q))

    async def _withdraw_during_rail(_container, _teaching):
        active.clear()
        return True

    monkeypatch.setattr(first_person_api, "_output_rail_passes", _withdraw_during_rail)
    container = SimpleNamespace(
        embedding=SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1, 0.2], "sparse": {}})
        ),
        serene_mind=None,
        openrouter=None,
        nim=None,
        ollama=None,
    )
    handler = getattr(chat_api.get_breath_teaching, "__wrapped__", chat_api.get_breath_teaching)
    user = {"id": "user-race", "tenant_id": "tenant-breath", "corpus_id": "corpus-breath"}

    with pytest.raises(HTTPException) as exc:
        await handler(MagicMock(), "serene_mind", user, container)

    assert exc.value.status_code == 503
    assert quote not in str(exc.value.detail)
    assert seen_scopes == [
        ("tenant-breath", "corpus-breath"),
        ("tenant-breath", "corpus-breath"),
    ]


@pytest.mark.asyncio
async def test_breath_teaching_enforce_mode_rejects_missing_scope(monkeypatch):
    from app.api import chat as chat_api
    from app.api import first_person as first_person_api

    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(first_person_api, "_pipeline", lambda *a, **k: MagicMock())
    monkeypatch.setattr(first_person_api, "_english_query", AsyncMock(side_effect=lambda q, c: q))
    monkeypatch.setattr(
        "services.first_person_llm_provider.resolve_first_person_llm", lambda _c: object()
    )
    container = SimpleNamespace(
        embedding=SimpleNamespace(
            encode_single_full_async=AsyncMock(return_value={"dense": [0.1], "sparse": {}})
        )
    )
    handler = getattr(chat_api.get_breath_teaching, "__wrapped__", chat_api.get_breath_teaching)

    with pytest.raises(HTTPException) as exc:
        await handler(MagicMock(), "serene_mind", {"id": "u-no-scope"}, container)
    assert exc.value.status_code == 403
