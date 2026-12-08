"""
Integration tests for /api/first-person/query route.
"""

from unittest.mock import create_autospec, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_container_async
from app.main import app
from domain.evidence_contract import EvidenceCandidate
from services.embedding_service import EmbeddingService
from services.first_person_pipeline import FirstPersonPipelineResult

client = TestClient(app)


class _PassRail:
    """Output rail that lets the answer through (the route fails closed without one)."""

    async def check_output(self, _text):
        return {"blocked": False, "reason": None}


@pytest.fixture(autouse=True)
def _enable_route(monkeypatch):
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    client.headers["X-Session-Id"] = "anon:test-session"
    from app.api.first_person import _pipeline

    _pipeline.cache_clear()  # a pipeline cached by one test must not leak into the next
    yield
    client.headers.pop("X-Session-Id", None)
    _pipeline.cache_clear()


def test_first_person_route_disabled_by_mode(monkeypatch):
    monkeypatch.setattr(settings, "first_person_mode", "disabled")
    monkeypatch.setitem(app.dependency_overrides, get_container_async, lambda: None)
    resp = client.post("/api/first-person/query", json={"query": "What is suffering?"})
    assert resp.status_code == 404
    assert "disabled" in resp.json()["detail"]


def test_first_person_route_disabled_by_flag(monkeypatch):
    """(g) flag off -> 404, even when first_person_mode is enabled."""
    monkeypatch.setattr(settings, "first_person_route_enabled", False)
    monkeypatch.setitem(app.dependency_overrides, get_container_async, lambda: None)
    resp = client.post("/api/first-person/query", json={"query": "What is suffering?"})
    assert resp.status_code == 404


def test_route_calls_real_embedding_method_via_autospec():
    """(b) an autospec'd EmbeddingService rejects a nonexistent method call.

    This is the regression test for the original defect: the old route
    called embedder.embed_query(), which does not exist on EmbeddingService.
    create_autospec raises AttributeError for any method not on the real class.
    """
    mock_embedding = create_autospec(EmbeddingService, instance=True)
    mock_embedding.encode_single_full_async.return_value = {"dense": [0.1] * 1024, "sparse": {}}

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline = mock_pipeline_cls.return_value
            mock_pipeline.execute.return_value = FirstPersonPipelineResult(
                answer_text="ok",
                citations=[],
                status="abstained",
                is_direct_answer=False,
                latency_ms=1.0,
            )
            resp = client.post(
                "/api/first-person/query",
                json={"query": "What is suffering?", "teacher_id": "preethaji"},
            )
        assert resp.status_code == 200
        mock_embedding.encode_single_full_async.assert_called_once_with("What is suffering?")
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_route_embedder_failure_is_503():
    mock_embedding = create_autospec(EmbeddingService, instance=True)
    mock_embedding.encode_single_full_async.side_effect = RuntimeError("boom")

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        resp = client.post("/api/first-person/query", json={"query": "What is suffering?"})
        assert resp.status_code == 503
        assert "boom" not in resp.text
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_route_missing_collection_is_503():
    mock_embedding = create_autospec(EmbeddingService, instance=True)

    async def _encode(_text):
        return {"dense": [0.1] * 1024, "sparse": {}}

    mock_embedding.encode_single_full_async.side_effect = _encode

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline = mock_pipeline_cls.return_value
            mock_pipeline.execute.side_effect = RuntimeError("Collection `x` doesn't exist")
            resp = client.post("/api/first-person/query", json={"query": "What is suffering?"})
        assert resp.status_code == 503
        assert "doesn't exist" not in resp.text
        assert resp.json()["detail"] == "First-person retrieval unavailable"
    finally:
        app.dependency_overrides.pop(get_container_async, None)


@pytest.mark.parametrize("evidence_status", ["legacy", "active", "withdrawn"])
def test_first_person_route_rechecks_canonical_citations(monkeypatch, evidence_status):
    from unittest.mock import AsyncMock

    governed = evidence_status != "legacy"
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", governed)
    evidence_id = "registered-passage"
    text = "Suffering is resistance to what is."
    evidence = EvidenceCandidate(
        evidence_id=evidence_id,
        source_id="vid1",
        source_url="https://youtube.com/watch?v=vid1",
        teacher_id="preethaji",
        speaker_verified=True,
        text=text,
        start_time=10,
        end_time=15,
        retrieval_source="fixture",
        rights_status="licensed",
    )
    resolve = AsyncMock(return_value={evidence_id: evidence} if evidence_status == "active" else {})
    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", resolve)
    mock_embedding = create_autospec(EmbeddingService, instance=True)

    async def _encode(_text):
        return {"dense": [0.1] * 1024, "sparse": {}}

    mock_embedding.encode_single_full_async.side_effect = _encode

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline = mock_pipeline_cls.return_value
            mock_pipeline.execute.return_value = FirstPersonPipelineResult(
                answer_text=text,
                citations=[
                    {
                        "video_id": "vid1",
                        **(
                            {"evidence_id": evidence_id, "source_version": evidence.source_version}
                            if governed
                            else {}
                        ),
                        "start_ms": 10000,
                        "end_ms": 15000,
                        "timestamp_seconds": 10,
                        "speaker": "Sri Preethaji",
                        "teacher_id": "preethaji",
                        "transcript_hash": "a" * 64,
                        "verbatim_text": "Suffering is resistance to what is.",
                        "source_url": "https://youtube.com/watch?v=vid1",
                        "video_url": "https://youtube.com/watch?v=vid1",
                        "text_snippet": "Suffering is resistance to what is.",
                        "confidence": 0.9,
                        "is_verbatim": True,
                        "provenance_kind": "speech_turn_clip",
                        "caption_status": "auto_transcript",
                    }
                ],
                status="success",
                is_direct_answer=True,
                latency_ms=25.0,
            )
            resp = client.post(
                "/api/first-person/query",
                json={"query": "What is suffering?", "teacher_id": "preethaji"},
            )
        assert resp.status_code == 200
        data = resp.json()
        if governed:
            # Final delivery resolves with the trusted request scope (Astra finding 1).
            resolve.assert_awaited_with(
                [evidence_id],
                tenant_id="oneness",
                corpus_id="askmukthiguru",
                require_explicit_scope=True,
            )
            assert resolve.await_count == (2 if evidence_status == "active" else 1)
        else:
            resolve.assert_not_awaited()
        if evidence_status == "withdrawn":
            assert data["status"] == "abstained"
            assert data["citations"] == []
            assert text not in data["answer_text"]
            return
        assert data["status"] == "success"
        assert data["answer_text"] == text
        assert data["is_direct_answer"] is True
        assert len(data["citations"]) == 1
        assert data["citations"][0]["speaker"] == "Sri Preethaji"
        assert data["citations"][0]["timestamp_seconds"] == 10
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_first_person_route_rejects_empty_query(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_container_async, lambda: None)
    resp = client.post("/api/first-person/query", json={"query": ""})
    assert resp.status_code == 422  # Pydantic validation error


def test_pipeline_factory_wires_a_real_redis_client_from_settings_url():
    """Regression: the route used to hard-code redis_client=None, so the exact
    cache never ran. redis.from_url() connects lazily -- constructing it here
    must not perform any socket I/O (no event-loop blocking, no live Redis
    write), it only needs to exist so the pipeline's cache calls have somewhere
    to go."""
    import redis as redis_lib

    from app.api.first_person import _pipeline

    pipeline = _pipeline(settings.first_person_collection, None)
    assert pipeline._redis is not None
    assert isinstance(pipeline._redis, redis_lib.Redis)


def test_pipeline_factory_degrades_to_no_cache_when_redis_construction_fails(monkeypatch):
    """A bad REDIS_URL (the only way construction itself can raise) must
    degrade to no cache, never a 500 at request time."""
    import app.api.first_person as first_person_module

    def _boom(*args, **kwargs):
        raise ValueError("bad redis url")

    monkeypatch.setattr(first_person_module.redis, "from_url", _boom)
    first_person_module._pipeline.cache_clear()
    try:
        pipeline = first_person_module._pipeline(settings.first_person_collection, None)
        assert pipeline._redis is None
    finally:
        first_person_module._pipeline.cache_clear()


# --- 2026-09-27: query translation + per-citation gloss ---------------------------

_HI_QUERY = "प्रेम क्या है?"
_CITATION = {
    "point_id": "p1",
    "video_id": "v1",
    "start_ms": 1000,
    "end_ms": 9000,
    "speaker": "Sri Preethaji",
    "verbatim_text": "Love is a state within you.",
}


class _FakeTranslation:
    def __init__(self, delay_s: float = 0.0):
        self.calls = []
        self.delay_s = delay_s

    async def translate_text(self, *, text, source_lang, target_lang):
        import asyncio

        self.calls.append((text, source_lang, target_lang))
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        return {"en": "What is love?", "hi": "प्रेम आपके भीतर की एक अवस्था है।"}[target_lang]


def _route_with(translation, body):
    mock_embedding = create_autospec(EmbeddingService, instance=True)
    mock_embedding.encode_single_full_async.return_value = {"dense": [0.1] * 1024, "sparse": {}}

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    _FakeContainer.translation = translation
    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline = mock_pipeline_cls.return_value
            mock_pipeline.execute.return_value = FirstPersonPipelineResult(
                answer_text=_CITATION["verbatim_text"],
                citations=[dict(_CITATION)],
                status="weak_match",
                is_direct_answer=False,
                latency_ms=1.0,
            )
            resp = client.post("/api/first-person/query", json=body)
        return resp, mock_embedding, mock_pipeline
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_non_english_query_is_embedded_in_english_and_both_forms_reach_pipeline():
    translation = _FakeTranslation()
    resp, embedding, pipeline = _route_with(translation, {"query": _HI_QUERY})
    assert resp.status_code == 200
    embedding.encode_single_full_async.assert_called_once_with("What is love?")
    kwargs = pipeline.execute.call_args.kwargs
    assert kwargs["query"] == _HI_QUERY  # cache key + safety checks see the seeker's words
    assert kwargs["retrieval_query"] == "What is love?"


def test_non_english_request_never_adds_generated_teaching_gloss():
    translation = _FakeTranslation()
    resp, _, _ = _route_with(translation, {"query": "What is love?", "language": "hi"})
    assert resp.status_code == 200
    body = resp.json()
    cit = body["citations"][0]
    assert body["answer_text"] == cit["verbatim_text"] == "Love is a state within you."
    assert "translated_text" not in cit
    assert "translated_language" not in cit


def test_route_abstains_when_answer_body_does_not_reconstruct_from_citations():
    mock_embedding = create_autospec(EmbeddingService, instance=True)
    mock_embedding.encode_single_full_async.return_value = {"dense": [0.1] * 1024, "sparse": {}}

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline_cls.return_value.execute.return_value = FirstPersonPipelineResult(
                answer_text="LLM-authored connective text.",
                citations=[dict(_CITATION)],
                status="success",
                is_direct_answer=True,
                latency_ms=1.0,
            )
            response = client.post("/api/first-person/query", json={"query": "What is love?"})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "abstained"
        assert body["citations"] == []
        assert body["answer_text"] == (
            "No verified first-person discourse found for this question."
        )
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_query_translation_timeout_embeds_raw_question(monkeypatch):
    monkeypatch.setattr(settings, "first_person_translation_timeout_s", 0.05)
    resp, embedding, _ = _route_with(
        _FakeTranslation(delay_s=1.0), {"query": _HI_QUERY + " (timeout)"}
    )
    assert resp.status_code == 200
    embedding.encode_single_full_async.assert_called_once_with(_HI_QUERY + " (timeout)")


def test_direct_route_projects_only_bounded_editorial_metadata():
    mock_embedding = create_autospec(EmbeddingService, instance=True)

    async def _encode(_text):
        return {"dense": [0.1] * 1024, "sparse": {}}

    mock_embedding.encode_single_full_async.side_effect = _encode

    class _FakeContainer:
        embedding = mock_embedding
        guardrails = _PassRail()

    app.dependency_overrides[get_container_async] = lambda: _FakeContainer()
    unsafe_editorial = {
        "status": "partial",
        "primary_intent": "definition",
        "candidate_facets": ["definition", "unregistered"],
        "teacher_scope": "preethaji",
        "facet_coverage": {"definition": "direct", "unregistered": "direct"},
        "candidate_contexts": 99,
        "selected_contexts": 99,
        "planner_version": "attacker-version",
        "selector_version": "attacker-version",
        "reasons": ["private-reason"],
        "group_span_counts": [99],
        "source_ids": ["private-source-id"],
        "event_scope": "private-event-name",
    }
    try:
        with patch("app.api.first_person.FirstPersonPipeline") as mock_pipeline_cls:
            mock_pipeline_cls.return_value.execute.return_value = FirstPersonPipelineResult(
                answer_text="No verified first-person discourse found for this question.",
                citations=[],
                status="abstained",
                is_direct_answer=False,
                latency_ms=1.0,
                editorial_set=unsafe_editorial,
            )
            response = client.post(
                "/api/first-person/query",
                json={"query": "What is love?", "teacher_id": "both"},
            )
        assert response.status_code == 200
        editorial = response.json()["editorial_set"]
        assert editorial["candidate_contexts"] == 8
        assert editorial["selected_contexts"] == 5
        assert editorial["candidate_facets"] == ["definition"]
        assert editorial["facet_coverage"] == {"definition": "direct"}
        assert editorial["selector_version"] == "first_person_set_selector_v3"
        assert not {"reasons", "group_span_counts", "source_ids", "event_scope"} & set(editorial)
    finally:
        app.dependency_overrides.pop(get_container_async, None)
