"""Boundary tests for the ChatEngine deep-module facade (C3).

Treats ChatEngine as a black box: only the public surface
(chat / chat_stream / chat_advanced / chat_advanced_stream) is exercised.
PipelineCoordinator and ChatStreamRequestOrchestrator are mocked at the
seam so these tests run without Docker, Supabase, Redis, or Ollama.

Per the deep-module-refactor RFC, row 1 of the Testing Strategy table.
"""

from __future__ import annotations

import asyncio
import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.chat_engine import ChatChunk, ChatEngine, ChatResult
from app.config import settings
from app.pipeline.result import PipelineResult
from app.schemas import ChatRequest

# ---------------------------------------------------------------------------
# Shared seams
# ---------------------------------------------------------------------------


class _DirectCoalescer:
    """In-process coalescer that just runs the callback — no Redis."""

    async def get_or_run(self, key, callback):
        return await callback()


def _make_pipeline_result(final_answer: str = "Mocked answer") -> PipelineResult:
    return PipelineResult(
        final_answer=final_answer,
        intent="QUERY",
        trace_id="trace-mock",
        latency_ms=42,
        model_used="mock-model",
        model_provider="mock",
        route_decision="standard",
        query_tier="standard",
        cache_hit=False,
        faithfulness_score=0.9,
    )


def _new_engine() -> ChatEngine:
    container = MagicMock()
    return ChatEngine(container)


def _basic_request(message: str) -> ChatRequest:
    return ChatRequest(user_message=message, messages=[])


# ---------------------------------------------------------------------------
# 1. Batch path — ChatEngine.chat_advanced delegates to PipelineCoordinator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_engine_process_batch():
    """chat_advanced returns a ChatResult populated from the mocked coordinator."""
    engine = _new_engine()

    mock_coord = MagicMock()
    mock_coord.execute = AsyncMock(return_value=_make_pipeline_result("Batch hello"))
    engine._coordinator = mock_coord  # bypass lazy import

    with patch("app.coalescer.build_coalescer", return_value=_DirectCoalescer()):
        result = await engine.chat_advanced(
            _basic_request("What is the Beautiful State?"),
            user={"id": "u1", "tenant_id": "default"},
        )

    assert isinstance(result, ChatResult)
    assert result.final_answer == "Batch hello"
    assert result.trace_id == "trace-mock"
    assert result.model_used == "mock-model"
    mock_coord.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# 2. Stream path — chat_advanced_stream yields ChatChunk objects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_engine_process_stream():
    """chat_advanced_stream yields ChatChunk objects from the stream queue."""
    engine = _new_engine()

    async def _fake_execute(*, stream_queue, **_kw):
        await stream_queue.put({"text": "Hello ", "is_final": False})
        await stream_queue.put({"text": "world", "is_final": True})
        return _make_pipeline_result("Hello world")

    mock_stream_host = MagicMock()
    mock_stream_host.coordinator.execute = _fake_execute
    engine._stream_coordinator = mock_stream_host  # bypass lazy import

    chunks: list[ChatChunk] = []
    async for chunk in engine.chat_advanced_stream(
        _basic_request("Stream me a response"), user={"id": "u2"}
    ):
        chunks.append(chunk)

    assert len(chunks) >= 2, "stream must yield at least the two pushed chunks"
    assert all(isinstance(c, ChatChunk) for c in chunks)
    assert chunks[-1].is_final is True
    assert "Hello" in chunks[0].text


# ---------------------------------------------------------------------------
# 3. Empty message — HTTPException 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_engine_error_handling_empty_message():
    """A whitespace-only message is rejected before it ever reaches ChatEngine.

    ChatRequest (app/schemas/__init__.py) now carries `str_strip_whitespace=True`
    + `min_length=1` (added in bf7ada3d, "real gates"). Pydantic strips the
    value and then checks min_length on the *stripped* result, so "   " is
    now rejected at schema construction the same way "" already was — this
    invariant moved one layer earlier and got strictly stronger, not weaker.
    `ChatEngine._validate`'s own `not message.strip()` branch (chat_engine.py
    :224) is therefore unreachable through the public `chat()`/`chat_advanced()`
    surface now; it still guards any internal caller that builds a ChatRequest
    a different way.
    """
    engine = _new_engine()

    with pytest.raises(ValidationError):
        await engine.chat("   ", user_id="u3")


# ---------------------------------------------------------------------------
# 4. Oversized message — HTTPException 400
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_engine_error_handling_oversized_message():
    """A message exceeding settings.max_input_length raises HTTPException 400."""
    engine = _new_engine()

    too_long = "a" * (settings.max_input_length + 1)
    # Keep it within the schema's hard cap (10000) so it reaches _validate.
    assert len(too_long) <= 10000

    with pytest.raises(HTTPException) as exc_info:
        await engine.chat(too_long, user_id="u4")

    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# 5. Telemetry — fire-and-forget _log_telemetry is scheduled after success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_engine_telemetry_fired():
    """After a successful batch chat, _log_telemetry is scheduled (fire-and-forget)."""
    engine = _new_engine()

    mock_coord = MagicMock()
    mock_coord.execute = AsyncMock(return_value=_make_pipeline_result("Telemetry check"))
    engine._coordinator = mock_coord

    telemetry_mock = AsyncMock()
    with (
        patch("app.coalescer.build_coalescer", return_value=_DirectCoalescer()),
        patch.object(ChatEngine, "_log_telemetry", telemetry_mock),
    ):
        await engine.chat_advanced(_basic_request("Did you log this?"), user={"id": "u5"})
        # Let the fire-and-forget create_task run.
        for _ in range(10):
            await asyncio.sleep(0)

    telemetry_mock.assert_awaited_once()
    # First positional arg is the ChatResult; ensure it carries the answer.
    args, _ = telemetry_mock.call_args
    assert args[0].final_answer == "Telemetry check"


@pytest.mark.asyncio
async def test_incognito_batch_chat_never_schedules_content_telemetry():
    """The temporary-chat contract suppresses telemetry even after success."""
    engine = _new_engine()
    mock_coord = MagicMock()
    mock_coord.execute = AsyncMock(return_value=_make_pipeline_result("Private response"))
    engine._coordinator = mock_coord

    telemetry_mock = AsyncMock()
    request = _basic_request("private question")
    request.incognito = True
    with (
        patch("app.coalescer.build_coalescer", return_value=_DirectCoalescer()),
        patch.object(ChatEngine, "_log_telemetry", telemetry_mock),
    ):
        await engine.chat_advanced(request, user={"id": "u-private"})
        for _ in range(3):
            await asyncio.sleep(0)

    telemetry_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_incognito_stream_never_schedules_content_telemetry():
    """Streaming Temporary Chat also suppresses content telemetry."""
    engine = _new_engine()

    async def _fake_execute(*, stream_queue, **_kw):
        await stream_queue.put({"text": "private ", "is_final": False})
        await stream_queue.put({"text": "stream", "is_final": True})
        return _make_pipeline_result("private stream")

    mock_stream_host = MagicMock()
    mock_stream_host.coordinator.execute = _fake_execute
    engine._stream_coordinator = mock_stream_host

    telemetry_mock = AsyncMock()
    request = _basic_request("private streaming question")
    request.incognito = True
    with patch.object(ChatEngine, "_log_telemetry", telemetry_mock):
        chunks = [
            chunk
            async for chunk in engine.chat_advanced_stream(request, user={"id": "u-private-stream"})
        ]
        for _ in range(3):
            await asyncio.sleep(0)

    assert chunks[-1].is_final is True
    telemetry_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_incognito_stream_failure_never_schedules_content_telemetry():
    """Failure or cancellation during incognito stream never persists content."""
    engine = _new_engine()

    async def _failing_execute(*, stream_queue, **_kw):
        await stream_queue.put({"text": "partial private text", "is_final": False})
        raise RuntimeError("simulated stream failure")

    mock_stream_host = MagicMock()
    mock_stream_host.coordinator.execute = _failing_execute
    engine._stream_coordinator = mock_stream_host

    telemetry_mock = AsyncMock()
    request = _basic_request("TEMP-20261122-ALPHA-9471 failure test")
    request.incognito = True
    with patch.object(ChatEngine, "_log_telemetry", telemetry_mock):
        chunks = [
            chunk async for chunk in engine.chat_advanced_stream(request, user={"id": "u-fail"})
        ]
        for _ in range(3):
            await asyncio.sleep(0)

    assert len(chunks) > 0
    telemetry_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_chat_positive_control_schedules_telemetry():
    """Positive control: ordinary non-incognito batch chat schedules telemetry."""
    engine = _new_engine()
    mock_coord = MagicMock()
    mock_coord.execute = AsyncMock(return_value=_make_pipeline_result("Ordinary response"))
    engine._coordinator = mock_coord

    telemetry_mock = AsyncMock()
    request = _basic_request("ordinary question")
    request.incognito = False
    with (
        patch("app.coalescer.build_coalescer", return_value=_DirectCoalescer()),
        patch.object(ChatEngine, "_log_telemetry", telemetry_mock),
    ):
        await engine.chat_advanced(request, user={"id": "u-ordinary"})
        for _ in range(3):
            await asyncio.sleep(0)

    telemetry_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# 6. Streaming final chunk normalizes dict citations same as the batch path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_engine_stream_final_chunk_coerces_dict_citations():
    """The streaming path's final ChatChunk must run citations through
    _coerce_citations like the batch path does — a raw list() pass-through
    would leak un-normalized citation dicts to streaming clients."""
    engine = _new_engine()

    dict_citations = [
        {"source_url": "https://example.com/teaching-1"},
        # No resolvable http(s) url — dropped, matching the Citation schema's
        # required `url` field (title-only entries are not citable).
        {"title": "Beautiful State", "doc_id": "unused"},
    ]

    async def _fake_execute(*, stream_queue, **_kw):
        await stream_queue.put({"text": "answer", "is_final": True})
        return dataclasses.replace(_make_pipeline_result("answer"), citations=dict_citations)

    mock_stream_host = MagicMock()
    mock_stream_host.coordinator.execute = _fake_execute
    engine._stream_coordinator = mock_stream_host

    chunks: list[ChatChunk] = []
    async for chunk in engine.chat_advanced_stream(
        _basic_request("Cite something"), user={"id": "u6"}
    ):
        chunks.append(chunk)

    final = chunks[-1]
    assert final.is_final is True
    assert final.citations == [
        {
            "url": "https://example.com/teaching-1",
            "title": None,
            "chunk_provenance": None,
            "speaker": None,
            "speaker_verified": None,
            "timestamp_seconds": None,
            "text_snippet": None,
            "transcript_status": None,
            "asr_artifacts": None,
            "epistemic_category": "paraphrase",
        }
    ]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))
