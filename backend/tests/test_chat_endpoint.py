from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_container
from app.main import app, get_current_user_from_supabase
from app.services.job_queue import QueueFullError
from services.auth_service import get_optional_user

client = TestClient(app)


@pytest.fixture(autouse=True)
def mock_coalescer():
    async def dummy_get_or_run(key, callback):
        return await callback()

    mock_coalescer_obj = MagicMock()
    mock_coalescer_obj.get_or_run = AsyncMock(side_effect=dummy_get_or_run)

    with (
        patch("app.orchestrator._coalescer.get_or_run", side_effect=dummy_get_or_run),
        patch("app.main.coalescer.get_or_run", side_effect=dummy_get_or_run),
        patch("app.coalescer.build_coalescer", return_value=mock_coalescer_obj),
        patch("app.pipeline.pipeline_coordinator.get_shared_vector_cache", return_value=None),
        patch("services.turboquant_cache.get_shared_vector_cache", return_value=None),
        patch("rag.nodes.on_device_intent._ENCODER", False),
    ):
        yield


def mock_get_current_user():
    return {"id": "test-user-id", "email": "test@example.com"}


def mock_get_container():
    mock_container = MagicMock()
    # Mock guardrails
    mock_container.guardrails = AsyncMock()
    mock_container.guardrails.check_input.return_value = {"blocked": False, "reason": None}
    mock_container.guardrails.check_output.return_value = {"blocked": False, "reason": None}
    mock_container.guardrails.is_available = True
    mock_container.guardrails.provider_name = "mock_provider"

    # Mock serene_mind
    mock_assessment = MagicMock()
    mock_assessment.level.value = 1
    mock_container.serene_mind = AsyncMock()
    mock_container.serene_mind.analyze_with_history.return_value = mock_assessment

    # Mock RAG pipeline
    mock_graph = AsyncMock()
    mock_graph.ainvoke.return_value = {
        "final_answer": "This is a mocked response",
        "meditation_step": 0,
        "citations": [],
        "intent": "general",
    }
    mock_container.rag_graph = mock_graph
    mock_container.standard_graph = mock_graph
    mock_container.fast_graph = mock_graph
    mock_container.deep_graph = mock_graph

    # Mock semantic cache
    mock_container.exact_cache = MagicMock()
    mock_container.exact_cache.get.return_value = None
    mock_container.semantic_cache = MagicMock()
    mock_container.semantic_cache.get.return_value = None
    mock_container.semantic_cache.is_available = True

    from app.coalescer import _InMemoryCoalescer

    mock_container.coalescer = _InMemoryCoalescer()

    # Mock Ollama
    mock_container.ollama = MagicMock()
    mock_container.ollama.health_check.return_value = True
    mock_container.ollama._circuit = MagicMock()
    mock_container.ollama._circuit.can_execute.return_value = True

    # Mock _service for circuit checking
    mock_service = MagicMock()
    mock_service._circuit = MagicMock()
    mock_service._circuit.can_execute.return_value = True
    mock_container.ollama._service = mock_service

    async def dummy_translate(text, src, tgt):
        return f"translated_{text}"

    mock_container.ollama.translate_text = dummy_translate

    # Mock Translation
    mock_container.translation = AsyncMock()

    async def dummy_translate_text(*, text: str, source_lang: str, target_lang: str, **kwargs):
        return f"translated_{text}"

    mock_container.translation.translate_text = dummy_translate_text

    # Mock Embedding
    mock_embedder = MagicMock()
    mock_embedder.embed_query = AsyncMock(return_value=[0.1] * 384)
    mock_embedder.embed_text = AsyncMock(return_value=[0.1] * 384)
    mock_embedder.health_check = lambda: True
    mock_container.embedding_service = mock_embedder
    mock_container.embedder = mock_embedder

    # Mock Qdrant and OCR
    mock_container.qdrant = MagicMock()
    mock_container.qdrant.health_check = lambda: True
    mock_container.qdrant.count = lambda: 100
    mock_container.ocr = MagicMock()
    mock_container.ocr.health_check = lambda: True

    # Mock language router
    from services.language_router import LanguageCode, LanguageDetection

    mock_lang = LanguageDetection(
        primary=LanguageCode.EN,
        confidence=0.9,
        is_codemixed=False,
        scripts_detected=["Latin"],
        recommendation="sarvam-30b",
    )
    mock_container.language_router = MagicMock()
    mock_container.language_router.detect.return_value = mock_lang

    # Mock profile service
    mock_container.profile_service = AsyncMock()
    mock_container.profile_service.get_profile.return_value = {}
    mock_container.user_profile = None  # None to avoid triggering ConversationMemory save attempt if not needed, or we can leave as is

    # Mock health_status
    mock_container.health_status = AsyncMock()
    mock_container.health_status.return_value = {
        "qdrant": True,
        "ollama": True,
        "embedding": True,
        "ocr": True,
        "guardrails": True,
        "semantic_cache": True,
        "total_chunks": 100,
    }

    # Model a conversation whose tenant provenance has been verified by the database.
    def mock_table(table_name):
        query_mock = MagicMock()
        if table_name == "conversations":

            def select_fn(cols):
                assert cols == "user_id,tenant_id"
                sel_mock = MagicMock()

                def eq_fn(field, val):
                    assert field == "id"
                    eq_mock = MagicMock()
                    eq_mock.execute.return_value.data = (
                        [{"user_id": "test-user-id", "tenant_id": "oneness"}]
                        if val == "test-session"
                        else []
                    )
                    return eq_mock

                sel_mock.eq = eq_fn
                return sel_mock

            query_mock.select = select_fn
        elif table_name == "chat_messages":
            query = query_mock.select.return_value
            query.eq.return_value = query
            query.order.return_value = query
            query.limit.return_value = query
            query.execute.return_value.data = []
        return query_mock

    mock_supabase = MagicMock()
    mock_supabase.table.side_effect = mock_table
    mock_container.supabase_client = mock_supabase
    mock_container.job_queue = None

    # Mock anonymous quota: the endpoint gate reserves atomically at request
    # time (check_and_record); failures release via reservation_id. AsyncMock
    # attribute access yields plain MagicMock children, so bind the methods
    # explicitly.
    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id=None,
    )
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    mock_container.anon_quota_service = mock_quota
    return mock_container


@pytest.fixture(autouse=True)
def _chat_dependency_overrides():
    # why: these were set at IMPORT time. tests/conftest.py snapshots `app.dependency_overrides`
    # per test and restores the snapshot, so import-time entries became permanent for the whole
    # process: every later unauthenticated request got this mocked user (graph-isolation's
    # "unauthenticated -> 401" saw 403). Scope them to this file's tests instead.
    overrides = {
        get_current_user_from_supabase: mock_get_current_user,
        get_optional_user: mock_get_current_user,
        get_container: mock_get_container,
    }
    # item assignment, not .update(): conftest's _MirroringOverrides mirrors get_container into
    # get_container_async in __setitem__ only.
    for dep, fn in overrides.items():
        app.dependency_overrides[dep] = fn
    try:
        yield
    finally:
        for dep in overrides:
            app.dependency_overrides.pop(dep, None)


@patch("app.main.telemetry_sink.log_query_trace")
def test_chat_endpoint_success(mock_log_query_trace):
    """Verify that the chat endpoint correctly returns a ChatResponse."""
    payload = {"user_message": "What is mindfulness?", "session_id": "test-session", "messages": []}
    response = client.post("/api/chat", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert "response" in data
    assert data["response"] == "This is a mocked response"
    assert data.get("blocked") is not True


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/v2"])
@pytest.mark.parametrize("fresh_path", ["incognito", "cache_bypass", "learning"])
def test_chat_batch_withholds_evidence_withdrawn_before_response(monkeypatch, endpoint, fresh_path):
    from app.api.chat import limiter
    from app.pipeline.pipeline_coordinator import PipelineCoordinator
    from app.pipeline.result import PipelineResult
    from services import chat_evidence

    withdrawn = False

    async def execute(*args, **kwargs):
        nonlocal withdrawn
        withdrawn = True
        return PipelineResult(
            final_answer="Formerly active teaching",
            citations=[{"evidence_id": "withdrawn-span"}],
        )

    async def current_records(*args, **kwargs):
        assert withdrawn
        return {}

    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(PipelineCoordinator, "execute", execute)
    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", current_records)
    for module in ("app.orchestrator", "app.chat_engine"):
        monkeypatch.setattr(
            f"{module}.requires_current_learning_state", lambda _user: fresh_path == "learning"
        )
    payload = {
        "user_message": "What is mindfulness?",
        "session_id": "test-session",
        "messages": [],
    }
    if fresh_path != "learning":
        payload[fresh_path] = True

    response = client.post(endpoint, json=payload)

    assert response.status_code == 409, response.text
    assert "Formerly active teaching" not in response.text
    assert "withdrawn-span" not in response.text


@patch("app.main.telemetry_sink.log_query_trace")
def test_chat_endpoint_empty_message(mock_log_query_trace):
    """Verify that an empty (whitespace-only) message is rejected.

    `ChatRequest.user_message` (app/schemas/__init__.py) carries
    `str_strip_whitespace=True` + `min_length=1` (added in bf7ada3d, "real
    gates"), so an all-whitespace message now fails Pydantic body validation
    with 422 before the endpoint's own handler code — and the old in-handler
    400 branch this test targeted no longer exists in app/api/chat.py.
    """
    payload = {"user_message": "   ", "session_id": "test-session", "messages": []}
    response = client.post("/api/chat", json=payload)
    assert response.status_code == 422


@patch("app.main.telemetry_sink.log_query_trace")
def test_chat_endpoint_indic_translation(mock_log_query_trace):
    """Verify that the chat endpoint translates Indic languages to and from English."""
    from services.language_router import LanguageCode, LanguageDetection

    mock_container = mock_get_container()
    mock_container.language_router.detect.return_value = LanguageDetection(
        primary=LanguageCode.HI,
        confidence=0.9,
        is_codemixed=False,
        scripts_detected=["Devanagari"],
        recommendation="sarvam-30b",
    )

    try:
        app.dependency_overrides[get_container] = lambda: mock_container
        payload = {
            "user_message": "ध्यान क्या है?",  # What is meditation in Hindi
            "session_id": "test-session",
            "messages": [],
            "language": "hi",
        }
        response = client.post("/api/chat", json=payload)

        assert response.status_code == 200
        data = response.json()
        assert "response" in data
        # The pipeline should return the translated final answer
        assert data["response"] == "translated_This is a mocked response"
    finally:
        app.dependency_overrides[get_container] = mock_get_container


@patch("app.main.telemetry_sink.log_query_trace")
def test_chat_endpoint_cache_hit_with_guardrails(mock_log_query_trace):
    """Verify that cached responses are checked by output guardrails before returning."""
    # Setup mock container with a cached response that would be blocked by guardrails
    mock_container = MagicMock()
    from app.coalescer import _InMemoryCoalescer

    mock_container.coalescer = _InMemoryCoalescer()
    mock_container.guardrails = AsyncMock()
    mock_container.guardrails.check_input.return_value = {"blocked": False, "reason": None}
    # Mock guardrails output check to block the response
    mock_container.guardrails.check_output.return_value = {
        "blocked": True,
        "reason": "Output moderated: medical_advice",
        "moderated_response": "I want to keep our conversation focused on spiritual wisdom. Let me share the teachings instead. 🙏",
    }
    mock_container.guardrails.is_available = True
    mock_container.guardrails.provider_name = "mock_provider"

    # Mock other dependencies
    mock_container.serene_mind = AsyncMock()
    mock_assessment = MagicMock()
    mock_assessment.level.value = 1
    mock_container.serene_mind.analyze_with_history.return_value = mock_assessment

    mock_graph = AsyncMock()
    mock_graph.ainvoke.return_value = {
        "final_answer": "This is a mocked response",
        "meditation_step": 0,
        "citations": [],
        "intent": "general",
    }
    mock_container.rag_graph = mock_graph
    mock_container.standard_graph = mock_graph
    mock_container.fast_graph = mock_graph
    mock_container.deep_graph = mock_graph

    # Mock semantic cache to return a cached response
    mock_container.exact_cache = MagicMock()
    mock_container.exact_cache.get.return_value = None
    mock_container.semantic_cache = MagicMock()
    mock_container.semantic_cache.get.return_value = {
        "response": "Take 2 aspirin and call me in the morning.",  # This would be blocked by medical advice guardrails
        "intent": "general",
        "meditation_step": 0,
        "citations": [],
    }
    mock_container.semantic_cache.is_available = True

    mock_container.ollama = MagicMock()
    mock_container.ollama.health_check.return_value = True
    mock_container.ollama._circuit = MagicMock()
    mock_container.ollama._circuit.can_execute.return_value = True

    # Mock _service for circuit checking
    mock_service = MagicMock()
    mock_service._circuit = MagicMock()
    mock_service._circuit.can_execute.return_value = True
    mock_container.ollama._service = mock_service

    async def dummy_translate(text, src, tgt):
        return f"translated_{text}"

    mock_container.ollama.translate_text = dummy_translate

    mock_container.translation = AsyncMock()

    async def dummy_translate_text(*, text: str, source_lang: str, target_lang: str, **kwargs):
        return f"translated_{text}"

    mock_container.translation.translate_text = dummy_translate_text

    mock_container.qdrant = MagicMock()
    mock_container.qdrant.health_check = lambda: True
    mock_container.qdrant.count = lambda: 100
    mock_container.ocr = MagicMock()
    mock_container.ocr.health_check = lambda: True

    from services.language_router import LanguageCode, LanguageDetection

    mock_lang = LanguageDetection(
        primary=LanguageCode.EN,
        confidence=0.9,
        is_codemixed=False,
        scripts_detected=["Latin"],
        recommendation="sarvam-30b",
    )
    mock_container.language_router = MagicMock()
    mock_container.language_router.detect.return_value = mock_lang

    mock_container.user_profile = None
    mock_container.health_status = AsyncMock()
    mock_container.health_status.return_value = {
        "qdrant": True,
        "ollama": True,
        "embedding": True,
        "ocr": True,
        "guardrails": True,
        "semantic_cache": True,
        "total_chunks": 100,
    }
    mock_supabase = MagicMock()
    mock_supabase.table().select().eq().execute.return_value.data = [
        {"user_id": "test-user-id", "tenant_id": "oneness"}
    ]
    mock_supabase.table().select().eq().order().execute.return_value.data = []
    mock_container.supabase_client = mock_supabase
    mock_container.job_queue = None

    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id=None,
    )
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    mock_container.anon_quota_service = mock_quota

    # Temporarily override the container dependency
    app.dependency_overrides[get_container] = lambda: mock_container

    payload = {"user_message": "Hello Mukthi Guru", "session_id": "test-session", "messages": []}
    response = client.post("/api/chat", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert "response" in data
    # The response should be the moderated version from guardrails, not the original cached response
    assert (
        data["response"]
        == "I want to keep our conversation focused on spiritual wisdom. Let me share the teachings instead. 🙏"
    )
    assert (
        data.get("blocked") is not True
    )  # blocked field indicates if the endpoint blocked input, not output moderation

    # Restore original mock
    app.dependency_overrides[get_container] = mock_get_container


def test_chat_endpoint_queue_full_releases_reservation():
    """QueueFullError after the gate must return the reservation, not burn it."""
    container = mock_get_container()

    full_queue = MagicMock()
    full_queue.enqueue = AsyncMock(side_effect=QueueFullError("queue full"))
    container.job_queue = full_queue

    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id="res-1",
    )
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    container.anon_quota_service = mock_quota

    app.dependency_overrides[get_container] = lambda: container

    try:
        payload = {"user_message": "Hello", "session_id": "test-session", "messages": []}
        response = client.post("/api/chat", json=payload)
        assert response.status_code == 429
        mock_quota.release.assert_awaited_once_with(
            {"id": "test-user-id", "email": "test@example.com"}, "res-1"
        )
    finally:
        app.dependency_overrides[get_container] = mock_get_container


def test_chat_endpoint_redis_outage_on_enqueue_returns_503_not_500():
    """Live chaos-testing discovery (2026-09-05): a Redis outage during
    job_queue.enqueue() used to raise redis.exceptions.ConnectionError
    uncaught, producing a generic HTTP 500 with no actionable signal. It must
    instead return a clean, retryable 503 and release the quota reservation
    (the interaction never entered the queue)."""
    import redis.exceptions

    container = mock_get_container()

    dead_queue = MagicMock()
    dead_queue.enqueue = AsyncMock(
        side_effect=redis.exceptions.ConnectionError("Connection refused")
    )
    container.job_queue = dead_queue

    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id="res-2",
    )
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    container.anon_quota_service = mock_quota

    app.dependency_overrides[get_container] = lambda: container

    try:
        payload = {"user_message": "Hello", "session_id": "test-session", "messages": []}
        response = client.post("/api/chat", json=payload)
        assert response.status_code == 503
        assert "Retry-After" in response.headers
        mock_quota.release.assert_awaited_once_with(
            {"id": "test-user-id", "email": "test@example.com"}, "res-2"
        )
    finally:
        app.dependency_overrides[get_container] = mock_get_container


def test_chat_endpoint_non_redis_enqueue_error_still_raises():
    """A bug elsewhere in enqueue() (not a Redis outage) must surface as a
    real 500, not be silently reclassified as a 503 retry-me response."""
    container = mock_get_container()

    buggy_queue = MagicMock()
    buggy_queue.enqueue = AsyncMock(side_effect=ValueError("not a connection problem"))
    container.job_queue = buggy_queue

    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id="res-3",
    )
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    container.anon_quota_service = mock_quota

    app.dependency_overrides[get_container] = lambda: container

    try:
        payload = {"user_message": "Hello", "session_id": "test-session", "messages": []}
        # TestClient re-raises unhandled server exceptions by default rather
        # than converting them to a response — confirming this propagates
        # (not silently reclassified as our new 503 branch) is the assertion.
        with pytest.raises(ValueError, match="not a connection problem"):
            client.post("/api/chat", json=payload)
    finally:
        app.dependency_overrides[get_container] = mock_get_container


def test_stream_endpoint_queue_full_releases_reservation():
    """Streaming endpoint QueueFullError must also return the reservation."""
    container = mock_get_container()

    full_queue = MagicMock()
    full_queue.enqueue = AsyncMock(side_effect=QueueFullError("queue full"))
    container.job_queue = full_queue

    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id="res-2",
    )
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    container.anon_quota_service = mock_quota

    app.dependency_overrides[get_container] = lambda: container

    try:
        payload = {"user_message": "Hello", "session_id": "test-session", "messages": []}
        response = client.post("/api/chat/stream", json=payload)
        assert response.status_code == 429
        mock_quota.release.assert_awaited_once_with(
            {"id": "test-user-id", "email": "test@example.com"}, "res-2"
        )
    finally:
        app.dependency_overrides[get_container] = mock_get_container


def test_stream_endpoint_empty_message_releases_reservation():
    """An inline-stream empty message never reaches the pipeline or the quota gate.

    `ChatRequest.user_message` now carries `min_length=1` with
    `str_strip_whitespace=True` (bf7ada3d), so a whitespace-only message fails
    FastAPI body validation (422) before the endpoint body — and therefore
    before `_enforce_anon_quota` — ever runs. There is no reservation to
    release, since none was ever taken; the same invariant is now enforced one
    layer earlier, and this test's job is to prove the quota gate is never
    invoked, not that its release was called.
    """
    container = mock_get_container()

    mock_quota = MagicMock()
    quota_ok = SimpleNamespace(
        quota_exceeded=False,
        remaining=5,
        total_limit=5,
        retry_after_seconds=0,
        reservation_id="res-3",
    )
    mock_quota.check_and_record = AsyncMock(return_value=quota_ok)
    mock_quota.inspect = AsyncMock(return_value=quota_ok)
    mock_quota.release = AsyncMock()
    mock_quota.claim = AsyncMock()
    container.anon_quota_service = mock_quota

    app.dependency_overrides[get_container] = lambda: container

    try:
        payload = {"user_message": "   ", "session_id": "test-session", "messages": []}
        response = client.post("/api/chat/stream", json=payload)
        assert response.status_code == 422
        mock_quota.check_and_record.assert_not_awaited()
        mock_quota.release.assert_not_awaited()
        container.rag_graph.ainvoke.assert_not_awaited()
    finally:
        app.dependency_overrides[get_container] = mock_get_container


def test_chat_endpoint_unauthorized_conversation_owner():
    """Verify that accessing another user's conversation returns 403 Forbidden."""

    def unauthorized_table(table_name):
        query_mock = MagicMock()
        if table_name == "conversations":
            sel_mock = MagicMock()

            def eq_fn(field, val):
                eq_mock = MagicMock()
                eq_mock.execute.return_value.data = [
                    {"user_id": "different-user-id", "tenant_id": "oneness"}
                ]
                return eq_mock

            sel_mock.eq = eq_fn
            query_mock.select.return_value = sel_mock
        return query_mock

    mock_unauth_supabase = MagicMock()
    mock_unauth_supabase.table.side_effect = unauthorized_table

    container = mock_get_container()
    container.supabase_client = mock_unauth_supabase

    app.dependency_overrides[get_container] = lambda: container

    try:
        payload = {"user_message": "Hello", "session_id": "unauthorized-session", "messages": []}
        response = client.post("/api/chat", json=payload)
        assert response.status_code == 403
        assert "Unauthorized" in response.json().get("detail", "")
    finally:
        app.dependency_overrides[get_container] = mock_get_container
