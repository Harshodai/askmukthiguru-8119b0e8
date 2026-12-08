"""ChatEngine — Unified Chat Processing Facade (C3).

A deep-module additive facade over the existing orchestrator layer.
It exposes a small, stable surface (``chat``, ``chat_stream``,
``chat_advanced``, ``chat_advanced_stream``) and delegates ALL real work
to the EXISTING ``PipelineCoordinator`` (batch + streaming) via the
existing ``app.pipeline`` and ``app.stream_orchestrator`` entry points.

Nothing in ``orchestrator.py``, ``stream_orchestrator.py``, or
``pipeline_coordinator.py`` is modified — ChatEngine is a pure
convenience wrapper that can be A/B tested against the current
``/api/chat`` endpoint without risk.

Usage::

    from app.chat_engine import ChatEngine
    engine = ChatEngine(container)

    # 80% case — simplest possible API
    text = await engine.chat("What is meditation?", user_id="u123")

    # Streaming, simple API
    async for chunk in engine.chat_stream("What is meditation?", user_id="u123"):
        print(chunk.text)

    # 20% case — full control (matches production endpoint)
    result = await engine.chat_advanced(chat_request, user={"id": "u123"})
    async for chunk in engine.chat_advanced_stream(chat_request, user):
        ...
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from app.config import settings
from app.dependencies import ServiceContainer
from app.grounding import grounding_state_for
from app.metrics import TPOT_SECONDS, TTFT_SECONDS
from app.pipeline.result import AnswerEvidence, GuidancePlan
from app.release_manifest import get_release_manifest
from app.sanitization import sanitize_log_input
from app.schemas import ChatRequest
from rag.memory import normalize_session_id
from services.chat_epistemic import (
    classify_chat_epistemic_category,
    tag_citations_epistemic_category,
)
from services.chat_evidence import TeachingEvidenceUnavailable, run_with_current_teaching_evidence
from services.seeker.consent import requires_current_learning_state
from services.tenant_context import (
    TenantContext,
    explicit_corpus_id_from_user,
)

logger = logging.getLogger(__name__)


class UserContext:
    """Minimal user context for the simple API."""

    def __init__(self, user_id: str, email: str = "", tenant_id: str = "default"):
        self.user_id = user_id
        self.email = email
        self.tenant_id = tenant_id


class ChatResult:
    """Unified result — works for both batch and streaming."""

    def __init__(self) -> None:
        self.final_answer: str = ""
        self.intent: str = ""
        self.citations: list[dict] = []
        self.blocked: bool = False
        self.block_reason: str = ""
        self.trace_id: str = ""
        self.latency_ms: int = 0
        self.model_used: str = ""
        self.model_provider: str = ""
        self.route_decision: str = ""
        self.query_tier: str = ""
        self.cache_hit: bool = False
        # PipelineResult.proactive_serene_mind is dict | None (trigger details),
        # not a bool — preserve the richer shape for callers.
        self.proactive_serene_mind: Any = None
        self.faithfulness_score: float | None = None
        self.hallucination_flag: bool = False
        self.meditation_step: int = 0
        self.follow_up_suggestions: list[str] = []
        self.node_timings: dict = {}
        self.audio_url: str | None = None
        self.kg_concept_nodes: list[str] = []
        self.daily_practice_card: dict[str, Any] | None = None
        self.grounding_state: str = "abstained"
        self.release_manifest: dict[str, Any] | None = None
        self.provenance_context: dict[str, Any] | None = None
        # PipelineResult has these; _execute_batch below never copied them onto
        # ChatResult, so any direct (unguarded) access on the /api/chat/v2 path
        # raised AttributeError on every real request. Defaults match
        # PipelineResult's own (app/pipeline/result.py).
        self.verification: dict | None = None
        # Platform copy (support line, safety boundaries) that no longer rides in
        # the answer body; the response model must carry it to the client.
        self.safety_notices: list[str] = []
        self.related_clips: list[dict] = []
        self.live_logistics_events: list[dict] = []
        self.answer_evidence: AnswerEvidence | None = None
        self.guidance_plan: GuidancePlan | None = None
        self.route_metadata: dict[str, Any] | None = None
        self.epistemic_category: str | None = None
        self.comprehension_recovery: dict[str, Any] | None = None
        self.prompt_tokens: int | None = None
        self.completion_tokens: int | None = None
        self.cost_estimate: float | None = None
        self.telemetry_model: str | None = None
        self.telemetry_provider: str | None = None


class ChatChunk:
    """Single chunk from a streaming response."""

    def __init__(
        self,
        text: str = "",
        is_final: bool = False,
        citations: list[dict] | None = None,
        grounding_state: str = "abstained",
        release_manifest: dict[str, Any] | None = None,
        epistemic_category: str | None = None,
        comprehension_recovery: dict[str, Any] | None = None,
    ):
        self.text = text
        self.is_final = is_final
        self.citations = citations or []
        self.grounding_state = grounding_state
        self.release_manifest = release_manifest
        self.epistemic_category = epistemic_category
        self.comprehension_recovery = comprehension_recovery


class ChatEngine:
    """Unified chat processing engine — deep-module facade.

    Hides:
      * Request validation + length cap
      * Intent classification / graph routing (delegated to pipeline)
      * Request coalescing (dedup of concurrent identical requests)
      * Response generation — batch or streaming
      * Telemetry logging (fire-and-forget)
      * Error handling and timeouts

    Delegates to the EXISTING ``PipelineCoordinator.execute`` for batch
    and streaming execution; ``ChatStreamRequestOrchestrator`` is used
    only as the host object that already wires a ``PipelineCoordinator``
    with the streaming queue contract.
    """

    # === Public API ===

    async def chat(self, message: str, user_id: str) -> str:
        """Simplest API — message + user_id, returns response text."""
        result = await self.chat_advanced(
            ChatRequest(user_message=message, messages=[]),
            user={"id": user_id, "tenant_id": "default"},
        )
        return result.final_answer

    async def chat_stream(self, message: str, user_id: str) -> AsyncIterator[ChatChunk]:
        """Simple streaming API — yields ChatChunk objects."""
        async for chunk in self._execute_stream(
            message=message,
            user={"id": user_id, "tenant_id": "default"},
            chat_request=ChatRequest(user_message=message, messages=[]),
        ):
            yield chunk

    async def chat_advanced(
        self,
        chat_request: ChatRequest,
        user: dict,
        is_benchmark: bool = False,
    ) -> ChatResult:
        """Full-control batch API."""
        return await self._execute_batch(chat_request, user, is_benchmark)

    async def chat_advanced_stream(
        self,
        chat_request: ChatRequest,
        user: dict,
    ) -> AsyncIterator[ChatChunk]:
        """Full-control streaming API."""
        async for chunk in self._execute_stream(
            message=chat_request.user_message,
            user=user,
            chat_request=chat_request,
        ):
            yield chunk

    # === Internal Implementation (hidden) ===

    def __init__(self, container: ServiceContainer) -> None:
        self._container = container
        self._coordinator: Any = None
        self._stream_coordinator: Any = None
        # PERF-1 (2026-08-10): Coalescer is a singleton — built once per ChatEngine
        # instance, NOT on every request. RedisCoalescer opens a connection pool;
        # rebuilding it per-request exhausts Redis connections under load.
        self._coalescer: Any = None

    def _get_coordinator(self):
        """Lazy init of PipelineCoordinator (batch path)."""
        if self._coordinator is None:
            from app.pipeline import PipelineCoordinator

            self._coordinator = PipelineCoordinator(self._container)
        return self._coordinator

    def _get_stream_coordinator(self):
        """Lazy init of ChatStreamRequestOrchestrator (streaming host)."""
        if self._stream_coordinator is None:
            from app.stream_orchestrator import ChatStreamRequestOrchestrator

            self._stream_coordinator = ChatStreamRequestOrchestrator(self._container)
        return self._stream_coordinator

    def _get_coalescer(self):
        """Lazy init of request coalescer — singleton per ChatEngine instance.

        The coalescer (Redis-backed or in-memory) must NOT be rebuilt per
        request: RedisCoalescer allocates a connection pool on construction,
        and rebuilding it on each call exhausts Redis connections under load.
        """
        if self._coalescer is None:
            from app.coalescer import build_coalescer

            self._coalescer = build_coalescer(
                redis_url=getattr(settings, "redis_url", None), ttl=60.0
            )
        return self._coalescer

    async def close(self) -> None:
        """Gracefully release coalescer resources (e.g. Redis connection pool)."""
        if self._coalescer is not None and hasattr(self._coalescer, "close"):
            try:
                await self._coalescer.close()
            except Exception:
                logger.debug("ChatEngine.close(): coalescer cleanup error (non-critical)")

    def _validate(self, message: str) -> None:
        if not message or not message.strip():
            raise HTTPException(status_code=400, detail="Message cannot be empty")
        if len(message) > settings.max_input_length:
            raise HTTPException(
                status_code=400,
                detail=f"Message too long. Max {settings.max_input_length} characters.",
            )

    def _build_coalesce_key(
        self,
        message: str,
        user_id: str,
        session_id: str,
        assistant_slug: str | None,
        language: str,
    ) -> str:
        manifest = get_release_manifest()
        assistant_tag = assistant_slug or "default"
        msg_digest = hashlib.sha256(message.encode("utf-8")).hexdigest()[:16]
        tenant_digest = hashlib.sha256(TenantContext.get().encode()).hexdigest()[:16]
        return (
            f"rag:v4:{manifest.release_id}:{manifest.policy_version}:{tenant_digest}:"
            f"{language}:{assistant_tag}:{user_id}:{session_id}:{msg_digest}"
        )

    async def _execute_batch(
        self,
        chat_request: ChatRequest,
        user: dict,
        is_benchmark: bool,
    ) -> ChatResult:
        start_time = time.time()
        message = chat_request.user_message.strip()
        user_id = user.get("id", "anonymous") if user else "anonymous"
        session_id = normalize_session_id(chat_request.session_id, user_id)
        assistant_slug = chat_request.assistant.slug if chat_request.assistant else None
        language = chat_request.language or "en"

        self._validate(message)

        coalesce_key = self._build_coalesce_key(
            message, user_id, session_id, assistant_slug, language
        )

        async def _run():
            coordinator = self._get_coordinator()
            return await coordinator.execute(
                user_msg=message,
                preferred_lang=language,
                chat_body=chat_request,
                meditation_step=chat_request.meditation_step,
                session_id=chat_request.session_id,
                user=user,
                is_benchmark=is_benchmark,
            )

        bypass_reuse = (
            chat_request.incognito
            or chat_request.cache_bypass
            or requires_current_learning_state(user_id)
        )
        try:
            pipeline_result = await run_with_current_teaching_evidence(
                None if bypass_reuse else self._get_coalescer(),
                coalesce_key,
                _run,
                # Corpus claim only: tenant stays the request context's, so the check never
                # invents a tenant conflict; without it a non-default corpus was checked as default.
                corpus_id=explicit_corpus_id_from_user(user),
            )
        except TeachingEvidenceUnavailable as exc:
            raise HTTPException(
                status_code=409, detail="The teaching evidence is no longer available."
            ) from exc
        except TimeoutError:
            logger.error("Pipeline timeout for user %s", sanitize_log_input(user_id))
            raise HTTPException(
                status_code=504,
                detail="The Guru took too long to respond. Please try again.",
            )

        result = ChatResult()
        result.final_answer = pipeline_result.final_answer

        result.intent = pipeline_result.intent
        result.meditation_step = pipeline_result.meditation_step
        result.citations = tag_citations_epistemic_category(
            self._coerce_citations(pipeline_result.citations)
        )
        result.blocked = pipeline_result.blocked
        result.block_reason = pipeline_result.block_reason or ""
        result.trace_id = pipeline_result.trace_id
        result.latency_ms = pipeline_result.latency_ms or int((time.time() - start_time) * 1000)
        result.model_used = pipeline_result.model_used or ""
        result.model_provider = pipeline_result.model_provider or ""
        result.route_decision = pipeline_result.route_decision
        result.query_tier = pipeline_result.query_tier or ""
        result.cache_hit = pipeline_result.cache_hit
        result.proactive_serene_mind = pipeline_result.proactive_serene_mind
        result.faithfulness_score = pipeline_result.faithfulness_score
        result.hallucination_flag = pipeline_result.hallucination_flag
        result.follow_up_suggestions = list(pipeline_result.follow_up_suggestions or [])
        result.node_timings = dict(pipeline_result.node_timings or {})
        result.citations_verified = pipeline_result.citations_verified
        result.orphan_citations_stripped = pipeline_result.orphan_citations_stripped
        result.audio_url = getattr(pipeline_result, "audio_url", None)
        result.kg_concept_nodes = list(getattr(pipeline_result, "kg_concept_nodes", []) or [])
        result.daily_practice_card = getattr(pipeline_result, "daily_practice_card", None)
        result.grounding_state = grounding_state_for(pipeline_result)
        result.release_manifest = (
            getattr(pipeline_result, "release_manifest", None) or get_release_manifest().to_dict()
        )
        result.provenance_context = getattr(pipeline_result, "provenance_context", None)
        result.verification = getattr(pipeline_result, "verification", None)
        result.safety_notices = list(
            (getattr(pipeline_result, "route_metadata", None) or {}).get("safety_notices") or []
        )
        result.related_clips = list(
            (getattr(pipeline_result, "route_metadata", None) or {}).get("related_clips") or []
        )
        result.live_logistics_events = list(
            getattr(pipeline_result, "live_logistics_events", None) or []
        )
        result.answer_evidence = getattr(pipeline_result, "answer_evidence", None)
        result.guidance_plan = getattr(pipeline_result, "guidance_plan", None)
        route_meta = getattr(pipeline_result, "route_metadata", None) or {}
        result.route_metadata = route_meta if not settings.is_production else None
        result.epistemic_category = classify_chat_epistemic_category(
            grounding_state=result.grounding_state,
            route_decision=result.route_decision,
            route_metadata=route_meta,
            citations=result.citations,
            citations_verified=result.citations_verified,
            verification=result.verification,
            blocked=result.blocked,
        )
        raw_recovery = route_meta.get("comprehension_recovery")
        result.comprehension_recovery = raw_recovery if isinstance(raw_recovery, dict) else None
        from app.pipeline.result import _NON_GENERATED_ROUTES
        from services.cost_tracker import token_accumulator_var

        acc = token_accumulator_var.get()
        if getattr(pipeline_result, "prompt_tokens", None) is not None:
            result.prompt_tokens = pipeline_result.prompt_tokens
            result.completion_tokens = getattr(pipeline_result, "completion_tokens", None)
            result.cost_estimate = getattr(pipeline_result, "cost_estimate", None)
            result.telemetry_model = getattr(pipeline_result, "telemetry_model", None)
            result.telemetry_provider = getattr(pipeline_result, "telemetry_provider", None)
        elif acc is not None and (
            acc.tokens_in > 0
            or acc.tokens_out > 0
            or acc.cost_usd > 0
            or acc.estimated_cost_usd > 0
            or acc.llm_calls
        ):
            total_cost = acc.cost_usd + acc.estimated_cost_usd
            result.prompt_tokens = acc.tokens_in
            result.completion_tokens = acc.tokens_out
            result.cost_estimate = round(total_cost, 6) if total_cost > 0 else 0.0
            result.telemetry_model = acc.model or None
            result.telemetry_provider = acc.provider or None
            if result.route_decision not in _NON_GENERATED_ROUTES:
                if acc.model and not result.model_used:
                    result.model_used = acc.model
                if acc.provider and not result.model_provider:
                    result.model_provider = acc.provider

        if not chat_request.incognito:
            # Content-bearing telemetry is disabled for ephemeral chats.
            asyncio.create_task(self._log_telemetry(result, user_id, session_id, message))

        return result

    async def _execute_stream(
        self,
        message: str,
        user: dict,
        chat_request: ChatRequest,
    ) -> AsyncIterator[ChatChunk]:
        self._validate(message)

        user_id = user.get("id", "anonymous") if user else "anonymous"
        # normalize for logging/telemetry parity (not strictly required by execute)
        _ = normalize_session_id(chat_request.session_id, user_id)
        language = chat_request.language or "en"

        stream_coordinator = self._get_stream_coordinator()
        stream_queue: asyncio.Queue = asyncio.Queue()

        pipeline_task = asyncio.create_task(
            stream_coordinator.coordinator.execute(
                user_msg=message,
                preferred_lang=language,
                chat_body=chat_request,
                meditation_step=chat_request.meditation_step,
                session_id=chat_request.session_id,
                user=user,
                is_benchmark=False,
                stream_queue=stream_queue,
            )
        )

        assembled_text: list[str] = []
        stream_started_at = time.monotonic()
        first_token_observed = False
        first_token_at: float | None = None
        streamed_chunks_count = 0

        try:
            while True:
                if pipeline_task.done() and stream_queue.empty():
                    break
                try:
                    item = await asyncio.wait_for(stream_queue.get(), timeout=1.0)
                except TimeoutError:
                    if pipeline_task.done():
                        break
                    continue
                if isinstance(item, dict):
                    chunk_text = item.get("text", "") or item.get("data", "") or ""
                    is_final = item.get("is_final", False)
                    assembled_text.append(chunk_text)
                    if not is_final:
                        # Mid-stream chunks yielded immediately for low latency
                        if chunk_text:
                            streamed_chunks_count += 1
                            if not first_token_observed:
                                first_token_observed = True
                                first_token_at = time.monotonic()
                                try:
                                    TTFT_SECONDS.labels(provider="pipeline").observe(
                                        first_token_at - stream_started_at
                                    )
                                except Exception:
                                    logger.debug("TTFT metric emission failed", exc_info=True)
                        yield ChatChunk(text=chunk_text, is_final=False)
                    # Final chunk handled below after tone adaptation
                else:
                    chunk_text = str(item)
                    assembled_text.append(chunk_text)
                    if chunk_text:
                        streamed_chunks_count += 1
                        if not first_token_observed:
                            first_token_observed = True
                            first_token_at = time.monotonic()
                            try:
                                TTFT_SECONDS.labels(provider="pipeline").observe(
                                    first_token_at - stream_started_at
                                )
                            except Exception:
                                logger.debug("TTFT metric emission failed", exc_info=True)
                    yield ChatChunk(text=chunk_text)
        except asyncio.CancelledError:
            logger.info("Chat stream cancelled by client; cancelling pipeline task")
            raise
        finally:
            if not pipeline_task.done():
                pipeline_task.cancel()
                try:
                    await pipeline_task
                except (asyncio.CancelledError, Exception):
                    pass

        try:
            pipeline_result = pipeline_task.result() if pipeline_task.done() else None
        except (asyncio.CancelledError, Exception) as pipe_exc:
            logger.error(f"Pipeline execution failed: {pipe_exc}", exc_info=True)
            yield ChatChunk(
                text="I'm experiencing a temporary issue. Please try again.",
                is_final=True,
                citations=[],
                grounding_state="system_error",
                release_manifest=get_release_manifest().to_dict(),
            )
            return
        citations = (
            tag_citations_epistemic_category(self._coerce_citations(pipeline_result.citations))
            if pipeline_result
            else []
        )

        # Final chunk — tone adaptation already ran inside the pipeline
        # (ToneAdapterStage), so the assembled result is the final voice.
        final_text = (
            pipeline_result.final_answer if pipeline_result else "".join(assembled_text).strip()
        )
        if final_text and not first_token_observed:
            try:
                TTFT_SECONDS.labels(provider="pipeline").observe(
                    time.monotonic() - stream_started_at
                )
            except Exception:
                logger.debug("TTFT metric emission failed", exc_info=True)
        elif first_token_observed and streamed_chunks_count > 1 and first_token_at is not None:
            try:
                tpot = (time.monotonic() - first_token_at) / max(1, streamed_chunks_count - 1)
                TPOT_SECONDS.labels(provider="pipeline").observe(tpot)
            except Exception:
                logger.debug("TPOT metric emission failed", exc_info=True)
        final_grounding_state = (
            grounding_state_for(pipeline_result) if pipeline_result else "system_error"
        )
        final_route_meta = (
            (getattr(pipeline_result, "route_metadata", None) or {}) if pipeline_result else {}
        )
        final_epistemic_category = (
            classify_chat_epistemic_category(
                grounding_state=final_grounding_state,
                route_decision=getattr(pipeline_result, "route_decision", None),
                route_metadata=final_route_meta,
                citations=citations,
                citations_verified=getattr(pipeline_result, "citations_verified", None),
                verification=getattr(pipeline_result, "verification", None),
                blocked=bool(getattr(pipeline_result, "blocked", False)),
            )
            if pipeline_result is not None
            else None
        )
        raw_final_recovery = final_route_meta.get("comprehension_recovery")
        final_comprehension_recovery = (
            raw_final_recovery if isinstance(raw_final_recovery, dict) else None
        )
        yield ChatChunk(
            text=final_text,
            is_final=True,
            citations=citations,
            grounding_state=final_grounding_state,
            release_manifest=getattr(pipeline_result, "release_manifest", None)
            or get_release_manifest().to_dict(),
            epistemic_category=final_epistemic_category,
            comprehension_recovery=final_comprehension_recovery,
        )

    async def _log_telemetry(
        self,
        result: ChatResult,
        user_id: str,
        session_id: str,
        user_msg: str,
    ) -> None:
        try:
            from app.telemetry_sink import QueryTrace

            sink = self._container.telemetry_sink
            await sink.log_query_trace(
                trace=QueryTrace(
                    query_id=result.trace_id,
                    session_id=session_id,
                    user_id=user_id,
                    query_text=user_msg,
                    model=result.model_used
                    or getattr(result, "telemetry_model", None)
                    or "unknown",
                    latency_ms=result.latency_ms,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    cost_estimate=result.cost_estimate,
                    status="ok",
                    created_at=result.created_at
                    if hasattr(result, "created_at")
                    else datetime.now(UTC).isoformat(),
                    response_text=result.final_answer,
                    citations=result.citations,
                    faithfulness=result.faithfulness_score,
                    citations_verified=result.citations_verified,
                    orphan_citations_stripped=result.orphan_citations_stripped,
                    spans=result.spans,
                )
            )
        except Exception as e:
            logger.warning(f"Telemetry logging failed (non-critical): {e}")

    @staticmethod
    def _coerce_citations(citations: Any) -> list[dict]:
        from app.orchestrator import _coerce_citations

        return _coerce_citations(citations)


if __name__ == "__main__":
    import asyncio
    import inspect
    from unittest.mock import MagicMock

    async def _self_check() -> None:
        dummy_container = MagicMock(spec=ServiceContainer)
        engine = ChatEngine(dummy_container)

        public = ["chat", "chat_stream", "chat_advanced", "chat_advanced_stream"]
        print("public methods:", ", ".join(public))

        assert hasattr(engine, "chat") and inspect.iscoroutinefunction(engine.chat), (
            "chat must be coroutine"
        )
        assert hasattr(engine, "chat_advanced") and inspect.iscoroutinefunction(
            engine.chat_advanced
        ), "chat_advanced must be coroutine"
        assert inspect.isasyncgenfunction(engine.chat_stream), "chat_stream must be async generator"
        assert inspect.isasyncgenfunction(engine.chat_advanced_stream), (
            "chat_advanced_stream must be async generator"
        )

        print("C3 OK")

    asyncio.run(_self_check())
