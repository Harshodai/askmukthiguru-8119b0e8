"""Mukthi Guru — Chat Stream Request Orchestrator (thin wrapper)

Delegates non-streaming work (cache, guardrails, graph result assembly)
to PipelineCoordinator. Keeps SSE streaming logic for real-time tokens.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time

from fastapi import BackgroundTasks, Request
from fastapi.responses import StreamingResponse

from app.config import settings
from app.dependencies import ServiceContainer
from app.log_safe import q_tag
from app.orchestrator import _stream_done_metadata
from app.pipeline import PipelineCoordinator
from app.release_manifest import to_public_manifest_dict
from app.sanitization import sanitize_log_input
from app.schemas import ChatRequest
from app.security_utils import is_benchmark_request
from app.telemetry_sink import QueryTrace
from guardrails.lightweight_handler import _HARMFUL_PATTERNS
from rag.memory import normalize_session_id
from services.anon_quota_port import QuotaResult
from services.chat_evidence import pipeline_evidence_current
from services.cost_tracker import TokenAccumulator, token_accumulator_var
from services.tenant_context import (
    TenantContext,
    explicit_corpus_id_from_user,
    get_tenant_id_from_user,
)

logger = logging.getLogger(__name__)


# P1-AI-8: compile harmful patterns once with IGNORECASE. The streaming
# filter matches them against a rolling window of recent streamed text
# (see _sse below) so phrases split across chunk boundaries are caught.
_HARMFUL_PATTERNS_COMPILED = [re.compile(p, re.IGNORECASE) for p in _HARMFUL_PATTERNS]

# Keep this many chars of recent streamed text for the rolling filter window.
# The longest pattern in _HARMFUL_PATTERNS is 28 chars; 38 is sufficient for
# boundary-spanning matches while cutting initial token TTFT latency penalty.
_STREAM_FILTER_WINDOW_CHARS = 38

# Prevent intermediary/browser buffering and stale replay of live SSE responses.
# Queued polling already uses the same contract in app.api.chat.
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _chunk_matches_harmful(window_text: str, patterns=None) -> bool:
    """Return True if any harmful pattern appears within the rolling window."""
    if patterns is None:
        patterns = _HARMFUL_PATTERNS_COMPILED
    return any(p.search(window_text) for p in patterns)


class ChatStreamRequestOrchestrator:
    """Thin orchestrator that delegates pipeline work to PipelineCoordinator."""

    def __init__(self, container: ServiceContainer) -> None:
        self.container = container
        self.coordinator = PipelineCoordinator(container)
        # Reuse the container's sink: a new one per request re-created its Redis client
        # (~100 times/min in the 2026-11-12 graded run).
        self.telemetry_sink = container.telemetry_sink

    async def orchestrate_stream(
        self,
        request: Request,
        chat_body: ChatRequest,
        background_tasks: BackgroundTasks,
        user: dict,
        anon_quota: QuotaResult | None = None,
        admission_slot: asyncio.Semaphore | None = None,
    ) -> StreamingResponse:
        """Execute streaming conversation pipeline.

        ``anon_quota`` is the reservation made at the endpoint gate for
        anonymous users; the stream keeps it when the pipeline completes and
        releases it on failures, cancellations, and blocked responses.

        ``admission_slot`` is the chat concurrency slot acquired by the
        endpoint (RP-A1). The slot is held while the pipeline runs and
        released exactly once: when the pipeline task ends or the SSE
        generator's finally runs (client disconnect), whichever comes first,
        or before returning for the pre-pipeline rejections below that never
        start a stream.
        A None slot is a crisis-bypass admission with nothing to release.
        """
        user_msg = chat_body.user_message.strip()
        preferred_lang = chat_body.language or "en"
        user_id = user.get("id", "anonymous") if user else "anonymous"
        assistant_slug = chat_body.assistant.slug if chat_body.assistant else None
        is_benchmark = is_benchmark_request(request)

        if not user_msg:
            # No pipeline work ran; give the admission reservation back.
            await self._release_anon_quota(user, anon_quota)
            if admission_slot is not None:
                admission_slot.release()

            async def _empty():
                yield "event: error\ndata: Message cannot be empty\n\n"

            return StreamingResponse(_empty(), media_type="text/event-stream", headers=_SSE_HEADERS)

        if len(user_msg) > settings.max_input_length:
            # Message rejected before pipeline work; give the reservation back.
            await self._release_anon_quota(user, anon_quota)
            if admission_slot is not None:
                admission_slot.release()
            msg = f"Message too long. Please keep it under {settings.max_input_length} characters."

            async def _too_long():
                yield f"event: error\ndata: {msg}\n\n"

            return StreamingResponse(
                _too_long(), media_type="text/event-stream", headers=_SSE_HEADERS
            )

        # Create an asyncio.Queue to receive streaming events
        stream_queue = asyncio.Queue()
        session_id = normalize_session_id(chat_body.session_id, user_id)

        acc = token_accumulator_var.get()
        _local_acc_token = None
        if acc is None:
            acc = TokenAccumulator()
            _local_acc_token = token_accumulator_var.set(acc)

        # Run execute as a background task (inherits token_accumulator_var snapshot)
        try:
            pipeline_task = asyncio.create_task(
                self.coordinator.execute(
                    user_msg=user_msg,
                    preferred_lang=preferred_lang,
                    chat_body=chat_body,
                    meditation_step=chat_body.meditation_step,
                    session_id=chat_body.session_id,
                    user=user,
                    is_benchmark=is_benchmark,
                    stream_queue=stream_queue,
                )
            )
        finally:
            if _local_acc_token is not None:
                token_accumulator_var.reset(_local_acc_token)

        # RP-A1: release-once for the admission slot. The SSE generator's
        # finally is the normal release point, but a generator that is never
        # iterated (client gone before the body starts, handler cancelled)
        # never runs its finally — so the pipeline task's completion releases
        # too. Whichever fires first wins; the second is a no-op.
        slot_released = False

        def _release_admission_slot(*_: object) -> None:
            nonlocal slot_released
            if admission_slot is not None and not slot_released:
                slot_released = True
                admission_slot.release()

        pipeline_task.add_done_callback(_release_admission_slot)

        async def evidence_current(result) -> bool:
            with TenantContext.scope(
                get_tenant_id_from_user(user),
                user_id=str(user.get("id") or ""),
                corpus_id=explicit_corpus_id_from_user(user),
            ):
                return await pipeline_evidence_current(result)

        # Stream result as SSE
        async def _sse():
            _sse_seq = 0

            def _sse_event(event_type: str, data: str) -> str:
                nonlocal _sse_seq
                _sse_seq += 1
                return f"event: {event_type}\nid: {_sse_seq}\ndata: {data}\n\n"

            tokens_streamed = 0
            _pending: str = ""  # buffered text not yet emitted to client
            _in_think = False  # live <think> sanitizer: inside a think block
            _think_buf = ""  # discarded think content / post-block remainder
            _ttft_recorded = False
            _ttft_val: float | None = None
            _stream_token_chunks = 0
            _t0 = asyncio.get_event_loop().time()
            completed = False
            governed_stream = settings.is_production or settings.canonical_chat_local_enabled
            try:
                yield _sse_event("status", "Query received, starting pipeline…")
                initial_stage = json.dumps(
                    {
                        "node": "input_guardrail",
                        "step": 1,
                        "total_steps": 8,
                        "strategy": "standard",
                    }
                )
                yield _sse_event("stage", initial_stage)

                HEARTBEAT_INTERVAL = 5.0
                while True:
                    disconnect_check = request.is_disconnected()
                    if inspect.isawaitable(disconnect_check) and await disconnect_check:
                        logger.info(
                            "SSE client disconnected; cancelling pipeline for user %s",
                            sanitize_log_input(str(user_id)),
                        )
                        return
                    if pipeline_task.done() and stream_queue.empty():
                        break

                    try:
                        if pipeline_task.done():
                            item = stream_queue.get_nowait()
                        else:
                            get_task = asyncio.create_task(stream_queue.get())
                            heartbeat = asyncio.create_task(asyncio.sleep(HEARTBEAT_INTERVAL))
                            done, pending = await asyncio.wait(
                                [pipeline_task, get_task, heartbeat],
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if get_task in done:
                                heartbeat.cancel()
                                item = get_task.result()
                            elif heartbeat in done:
                                get_task.cancel()
                                try:
                                    await get_task
                                except asyncio.CancelledError:
                                    pass
                                if tokens_streamed == 0:
                                    yield _sse_event(
                                        "status", "The Guru is connecting with the teachings..."
                                    )
                                continue
                            else:
                                get_task.cancel()
                                heartbeat.cancel()
                                try:
                                    await get_task
                                except asyncio.CancelledError:
                                    pass
                                if stream_queue.empty():
                                    break
                                item = stream_queue.get_nowait()
                    except (asyncio.QueueEmpty, ValueError):
                        break

                    # Process streaming item
                    if isinstance(item, dict):
                        event_type = item.get("event", "status")
                        if governed_stream and event_type not in {"status", "stage"}:
                            continue
                        event_data = item.get("data", "")
                        if isinstance(event_data, (dict, list)):
                            event_data = json.dumps(event_data)
                        yield _sse_event(event_type, event_data)
                    elif isinstance(item, str) and not governed_stream:
                        _stream_token_chunks += 1
                        if not _ttft_recorded:
                            _ttft_val = asyncio.get_event_loop().time() - _t0
                            try:
                                from app.metrics import TTFT_SECONDS

                                TTFT_SECONDS.labels(provider="stream").observe(_ttft_val)
                            except Exception as _e:
                                logger.debug(
                                    "[stream cleanup] suppressed non-critical error: %s", _e
                                )
                            _ttft_recorded = True
                        # Emit raw token as-is: whitespace and newlines are
                        # significant for readability during streaming.
                        # Final answer cleanup runs on the assembled text
                        # in generation.py (_clean_inline_citations there).
                        if not item:
                            continue
                        # P1-AI-8: streaming safety filter with pending buffer.
                        # Chunks are accumulated in _pending before emission.
                        # Only the safe prefix (everything before the last
                        # _STREAM_FILTER_WINDOW_CHARS chars) is flushed each
                        # turn; the tail is kept buffered so a pattern spanning
                        # a chunk boundary is always caught before any of its
                        # text reaches the client.
                        # Count ALL text (including discarded) in tokens_streamed
                        # so the tokens_streamed==0 fallback cannot re-emit the
                        # unfiltered final answer after a safety hit.
                        tokens_streamed += len(item)
                        _pending += item
                        # Phase 4: live <think> sanitizer. Reasoning models can
                        # leak <think>...</think> blocks mid-stream. This
                        # in-flight buffer state machine pauses client emission
                        # while inside a block, discards through </think>, then
                        # resumes. It runs on _pending (whose tail is already
                        # held back from the client), so tags split across token
                        # boundaries resolve once the remainder arrives instead
                        # of leaking partially.
                        while True:
                            if _in_think and _pending:
                                _think_buf += _pending
                                _pending = ""
                            if not _in_think:
                                _think_open = _pending.find("<think>")
                                if _think_open == -1:
                                    if "</think>" in _pending:
                                        logger.debug(
                                            "SSE <think> sanitizer: stray </think> without opener; stripping"
                                        )
                                        _pending = _pending.replace("</think>", "")
                                    break
                                if "<think>" in _pending[_think_open + len("<think>") :]:
                                    logger.warning(
                                        "SSE <think> sanitizer: nested <think> opener; discarding through first </think>"
                                    )
                                _think_buf = _pending[_think_open + len("<think>") :]
                                _pending = _pending[:_think_open]
                                _in_think = True
                            _think_close = _think_buf.find("</think>")
                            if _think_close == -1:
                                break
                            _after = _think_buf[_think_close + len("</think>") :]
                            _think_buf = ""
                            _in_think = False
                            # Visible text after the block resumes through the
                            # normal emission path; loop again for back-to-back blocks.
                            _pending = _pending + _after
                        # Scan the buffer for a harmful pattern.
                        match = None
                        for _pat in _HARMFUL_PATTERNS_COMPILED:
                            m = _pat.search(_pending)
                            if m and (match is None or m.start() < match.start()):
                                match = m
                        if match is not None:
                            # Flush the safe text that appeared before the match.
                            safe_prefix = _pending[: match.start()]
                            if safe_prefix:
                                yield _sse_event(
                                    "token", safe_prefix.replace(chr(10), chr(92) + "n")
                                )
                            yield _sse_event("token", "[SAFETY_FILTER]")
                            # Keep anything after the match in the buffer so
                            # subsequent chunks can still be safety-checked.
                            _pending = _pending[match.end() :]
                            continue
                        # Flush the safe prefix; keep the tail buffered.
                        if len(_pending) > _STREAM_FILTER_WINDOW_CHARS:
                            safe_prefix = _pending[:-_STREAM_FILTER_WINDOW_CHARS]
                            _pending = _pending[-_STREAM_FILTER_WINDOW_CHARS:]
                            escaped = safe_prefix.replace("\n", "\\n")
                            yield _sse_event("token", escaped)

                # Pipeline task completed
                result = await pipeline_task
                if acc is not None and (
                    acc.tokens_in > 0
                    or acc.tokens_out > 0
                    or acc.cost_usd > 0
                    or acc.estimated_cost_usd > 0
                    or acc.llm_calls
                ):
                    total_cost = acc.cost_usd + acc.estimated_cost_usd
                    result = result.with_token_usage(
                        prompt_tokens=acc.tokens_in,
                        completion_tokens=acc.tokens_out,
                        cost_estimate=round(total_cost, 6) if total_cost > 0 else 0.0,
                        model_used=acc.model or None,
                        model_provider=acc.provider or None,
                    )
                if not result.blocked and not await evidence_current(result):
                    yield _sse_event("error", "Teaching response unavailable")
                    return
                completed = True
            except TimeoutError:
                logger.error(
                    f"Pipeline timeout for user {sanitize_log_input(str(user_id))}: "
                    f"query={q_tag(user_msg)}"
                )
                yield _sse_event("error", "The Guru took too long to respond. Please try again.")
                return
            except Exception as e:
                logger.error(f"Pipeline execution failed: {e}")
                yield _sse_event("error", "Internal server error")
                return
            finally:
                # RP-A1: the admission slot is released FIRST and
                # unconditionally — a disconnect (GeneratorExit) or a
                # cancellation raised by the cleanup below must never leak it.
                _release_admission_slot()
                if not pipeline_task.done():
                    pipeline_task.cancel()
                    try:
                        await pipeline_task
                    except asyncio.CancelledError:
                        pass
                    except Exception as _e:
                        logger.debug("[stream cleanup] suppressed non-critical error: %s", _e)
                if not completed:
                    # Pipeline failed, timed out, or the client disconnected
                    # before it finished — return the reserved slot.
                    await self._release_anon_quota(user, anon_quota)

            # If blocked, emit only done
            if result.blocked:
                # Blocked responses do not consume a quota slot (preserves the
                # historical no-charge behavior for guardrail-blocked streams).
                await self._release_anon_quota(user, anon_quota)
                yield _sse_event("token", result.final_answer)
                meta = json.dumps(
                    {
                        "blocked": True,
                        "block_reason": result.block_reason,
                        "intent": result.intent,
                        "release_manifest": to_public_manifest_dict(
                            getattr(result, "release_manifest", None)
                        ).model_dump(),
                    }
                )
                yield _sse_event("done", meta)
                return

            # Anonymous quota commit point: mark the reservation claimed so it
            # counts against the window until natural expiry. The turn was
            # reserved atomically at admission (check_and_record in the
            # endpoint gate); failures and cancellations already released it
            # in the finally block above. No-op for authenticated users.

            # Flush any buffered text held back by the pending safety buffer.
            # End-of-stream means no more chunks can complete a harmful pattern,
            # so the tail is safe to emit. An unterminated <think> block is
            # discarded, never flushed (edge case: stream ended mid-reasoning).
            if _in_think:
                logger.warning(
                    "SSE <think> sanitizer: unterminated <think> block at stream end; discarding %d buffered chars",
                    len(_think_buf),
                )
                _think_buf = ""
                _in_think = False
            if _pending:
                escaped = _pending.replace("\n", "\\n")
                yield _sse_event("token", escaped)
                _pending = ""

            await self._claim_anon_quota(user, anon_quota)
            if governed_stream and not await evidence_current(result):
                yield _sse_event("error", "Teaching response unavailable")
                return

            # Simulate streaming if no real-time tokens were received (e.g. cache hit)
            if not governed_stream and tokens_streamed == 0:
                final = result.final_answer
                for i in range(0, len(final), 20):
                    chunk = final[i : i + 20]
                    escaped = chunk.replace("\n", "\\n")
                    yield _sse_event("token", escaped)
                    await asyncio.sleep(0.01)

            # T1-18 (UX-005): Done event with metadata (citations, labels,
            # safety notices) is emitted before final text so clients never
            # receive final text without authoritative metadata.
            meta = json.dumps(_stream_done_metadata(result))
            yield _sse_event("done", meta)

            # The generator can be suspended after done while a release is withdrawn.
            if governed_stream and not await evidence_current(result):
                yield _sse_event("error", "Teaching response unavailable")
                return

            # The pipeline may have normalized the raw streamed model text after
            # generation (for example, an evidence-aware refusal or bounded
            # non-doctrinal fallback). Emit the authoritative final answer
            # separately so clients do not persist an earlier raw refusal.
            final_payload = json.dumps(result.final_answer, ensure_ascii=False)
            yield _sse_event("final", final_payload)

            # Observe TPOT (Time Per Output Token)
            if _ttft_recorded and _ttft_val is not None and _stream_token_chunks > 1:
                try:
                    from app.metrics import TPOT_SECONDS

                    stream_elapsed = asyncio.get_event_loop().time() - _t0
                    tpot = (stream_elapsed - _ttft_val) / max(1, _stream_token_chunks - 1)
                    TPOT_SECONDS.labels(provider="stream").observe(tpot)
                except Exception as _e:
                    logger.debug("[stream cleanup] suppressed non-critical error: %s", _e)

            if not chat_body.incognito:
                # Content-bearing telemetry is disabled for ephemeral chats.
                background_tasks.add_task(
                    self._log_telemetry, result, user_id, session_id, user_msg, assistant_slug
                )

        return StreamingResponse(_sse(), media_type="text/event-stream", headers=_SSE_HEADERS)

    async def _claim_anon_quota(
        self,
        user: dict,
        quota: QuotaResult | None,
    ) -> None:
        """Mark the anonymous-quota reservation committed (completed stream)."""
        if quota is None or quota.reservation_id is None:
            return
        try:
            await self.container.anon_quota_service.claim(user, quota.reservation_id)
        except Exception as exc:
            logger.debug(f"anon quota claim failed (non-fatal): {exc}")

    async def _release_anon_quota(
        self,
        user: dict,
        quota: QuotaResult | None,
    ) -> None:
        """Give the anonymous-quota reservation back (failed/cancelled/blocked)."""
        if quota is None or quota.reservation_id is None:
            return
        try:
            await self.container.anon_quota_service.release(user, quota.reservation_id)
        except Exception as exc:
            logger.debug(f"anon quota release failed (non-fatal): {exc}")

    async def _log_telemetry(
        self,
        result,
        user_id: str,
        session_id: str,
        user_msg: str,
        assistant_slug: str | None = None,
    ) -> None:
        """Log query trace to telemetry sink."""
        try:
            await self.telemetry_sink.log_query_trace(
                trace=QueryTrace(
                    query_id=result.trace_id,
                    session_id=session_id,
                    user_id=user_id,
                    query_text=user_msg,
                    model=result.model_used
                    or getattr(result, "telemetry_model", None)
                    or "unknown",
                    latency_ms=result.latency_ms,
                    prompt_tokens=getattr(result, "prompt_tokens", None),
                    completion_tokens=getattr(result, "completion_tokens", None),
                    cost_estimate=getattr(result, "cost_estimate", None),
                    status="ok" if result.intent != "ERROR" else "error",
                    created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    response_text=result.final_answer,
                    citations=result.citations,
                    faithfulness=result.faithfulness_score,
                    answer_relevancy=result.answer_relevancy,
                    context_precision=result.context_precision,
                    context_recall=result.context_recall,
                    hallucination_flag=result.hallucination_flag,
                    confidence_score=result.confidence_score,
                    judge_reasoning=result.judge_reasoning,
                    retrieval_metadata=result.retrieval_metadata,
                    spans=result.spans,
                    trigger_events=result.trigger_events,
                    safety_events=result.safety_events,
                    provider=result.model_provider or getattr(result, "telemetry_provider", None),
                    route_decision=result.route_decision,
                    cache_hit=result.cache_hit,
                    tokens_per_second=round(
                        max(1, len(result.final_answer.split()))
                        / max(result.latency_ms / 1000, 0.001),
                        2,
                    )
                    if result.latency_ms
                    else 0.0,
                    evaluation_trace=result.evaluation_trace,
                    assistant_slug=assistant_slug,
                    citations_verified=result.citations_verified,
                    orphan_citations_stripped=result.orphan_citations_stripped,
                )
            )
        except Exception as e:
            logger.warning(f"Telemetry logging failed (non-fatal): {e}")
