"""Mukthi Guru — Chat Request Orchestrator (thin wrapper)

Design Patterns:
  - Facade: Delegates all pipeline logic to PipelineCoordinator
  - Telemetry: Adds background trace logging after coordinator result
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import asdict
from typing import Any

from fastapi import BackgroundTasks, HTTPException, Request

from app.answer_contract import build_public_answer_fields
from app.coalescer import build_coalescer
from app.config import settings
from app.dependencies import ServiceContainer
from app.grounding import grounding_state_for
from app.log_safe import q_tag
from app.pipeline import PipelineCoordinator
from app.release_manifest import get_release_manifest, to_public_manifest_dict
from app.sanitization import sanitize_log_input
from app.schemas import ChatRequest, ChatResponse
from app.schemas.compliance_provenance import AIProvenanceManifest
from app.security_utils import is_benchmark_request
from app.telemetry_sink import QueryTrace
from rag.memory import normalize_session_id
from services.chat_epistemic import (
    classify_chat_epistemic_category,
    classify_citation_epistemic_category,
)
from services.chat_evidence import TeachingEvidenceUnavailable, run_with_current_teaching_evidence
from services.cost_tracker import token_accumulator_var
from services.seeker.consent import requires_current_learning_state
from services.tenant_context import (
    TenantContext,
    explicit_corpus_id_from_user,
    get_tenant_id_from_user,
)

logger = logging.getLogger(__name__)

# Module-level coalescer for concurrent RAG pipeline deduplication
_coalescer = build_coalescer(redis_url=getattr(settings, "redis_url", None), ttl=60.0)


class ChatRequestOrchestrator:
    """Thin orchestrator that delegates pipeline work to PipelineCoordinator."""

    def __init__(self, container: ServiceContainer) -> None:
        self.container = container
        self.coordinator = PipelineCoordinator(container)
        # Reuse the container's sink: a new one per request re-created its Redis client
        # (~100 times/min in the 2026-11-12 graded run).
        self.telemetry_sink = container.telemetry_sink

    async def orchestrate(
        self,
        request: Request,
        chat_body: ChatRequest,
        background_tasks: BackgroundTasks,
        user: dict,
        job_id: str | None = None,
    ) -> ChatResponse:
        """Execute full pipeline and log telemetry."""
        user_msg = chat_body.user_message.strip()
        preferred_lang = chat_body.language or "en"
        user_id = user.get("id", "anonymous") if user else "anonymous"
        session_id = normalize_session_id(chat_body.session_id, user_id)
        assistant_slug = chat_body.assistant.slug if chat_body.assistant else None

        if not user_msg:
            raise HTTPException(status_code=400, detail="Message cannot be empty")

        if len(user_msg) > settings.max_input_length:
            raise HTTPException(
                status_code=400,
                detail=f"Message too long. Please keep it under {settings.max_input_length} characters.",
            )

        is_benchmark = is_benchmark_request(request)

        # Deduplicate concurrent turns within the same tenant, user and session.
        assistant_tag = assistant_slug or "default"
        _msg_digest = hashlib.sha256(user_msg.encode("utf-8")).hexdigest()[:16]
        _manifest = get_release_manifest()
        tenant_digest = hashlib.sha256(TenantContext.get().encode()).hexdigest()[:16]
        _coalesce_key = (
            f"rag:v4:{_manifest.release_id}:{_manifest.policy_version}:{tenant_digest}:"
            f"{preferred_lang}:{assistant_tag}:{user_id}:{session_id}:{_msg_digest}"
        )

        async def _run_pipeline():
            return await self.coordinator.execute(
                user_msg=user_msg,
                preferred_lang=preferred_lang,
                chat_body=chat_body,
                meditation_step=chat_body.meditation_step,
                session_id=chat_body.session_id,
                user=user,
                is_benchmark=is_benchmark,
                job_id=job_id,
            )

        bypass_reuse = (
            chat_body.incognito
            or chat_body.cache_bypass
            or requires_current_learning_state(user_id)
        )
        try:
            result = await run_with_current_teaching_evidence(
                None if bypass_reuse else _coalescer,
                _coalesce_key,
                _run_pipeline,
                # Corpus claim only: tenant stays the request context's, so the check never
                # invents a tenant conflict; without it a non-default corpus was checked as default.
                corpus_id=explicit_corpus_id_from_user(user),
            )
        except TeachingEvidenceUnavailable as exc:
            raise HTTPException(
                status_code=409, detail="The teaching evidence is no longer available."
            ) from exc
        except TimeoutError:
            logger.error(
                "Pipeline timeout for user %s: query=%s",
                sanitize_log_input(user_id),
                q_tag(user_msg),
            )
            raise HTTPException(
                status_code=504,
                detail="The Guru took too long to respond. Please try again.",
            )

        acc = token_accumulator_var.get()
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

        if not chat_body.incognito:
            # Content-bearing telemetry is disabled for ephemeral chats.
            background_tasks.add_task(
                self._log_telemetry,
                result=result,
                user_id=user_id,
                session_id=session_id,
                user_msg=user_msg,
                assistant_slug=assistant_slug,
            )

            # Increment turn counter for batched layered memory processing.
            background_tasks.add_task(
                _increment_turn_counter,
                user_id,
            )

        response_grounding_state = grounding_state_for(result)
        logger.info(
            "CHAT_STAGE_TIMING job_id=%s trace_id=%s total_ms=%s node_timings=%s cache_hit=%s "
            "query_tier=%s grounding_state=%s provider=%s",
            job_id or "-",
            result.trace_id,
            result.latency_ms,
            result.node_timings or {},
            bool(result.cache_hit),
            result.query_tier or "unknown",
            response_grounding_state,
            result.model_provider or "unknown",
        )

        coerced_citations = _coerce_citations(result.citations)
        route_meta = getattr(result, "route_metadata", None) or {}
        epistemic_category = classify_chat_epistemic_category(
            grounding_state=response_grounding_state,
            route_decision=result.route_decision,
            route_metadata=route_meta,
            citations=coerced_citations,
            citations_verified=result.citations_verified,
            verification=result.verification,
            blocked=bool(result.blocked),
        )
        raw_recovery = route_meta.get("comprehension_recovery")
        comprehension_recovery = raw_recovery if isinstance(raw_recovery, dict) else None

        return ChatResponse(
            response=result.final_answer,
            intent=result.intent,
            meditation_step=result.meditation_step,
            # THIS is the live serializer: queue_worker_factory -> this
            # ChatResponse -> _response_to_dict(model_dump) -> Redis ->
            # ChatResponse(**job["result"]) at api/chat.py:624. The builder in
            # chat_v2_endpoint serves the A/B ChatEngine surface and
            # PipelineResult.to_chat_response() has ZERO production callers --
            # fixing either one leaves production unchanged.
            evaluation_trace=result.evaluation_trace or None,
            retrieval_metadata=result.retrieval_metadata or None,
            citations=coerced_citations,
            blocked=result.blocked,
            block_reason=result.block_reason,
            trace_id=result.trace_id,
            latency_ms=result.latency_ms,
            model_used=result.model_used,
            model_provider=result.model_provider,
            route_decision=result.route_decision,
            query_tier=result.query_tier,
            cache_hit=result.cache_hit,
            proactive_serene_mind=result.proactive_serene_mind,
            faithfulness_score=result.faithfulness_score,
            hallucination_flag=result.hallucination_flag,
            verification=result.verification,
            citations_verified=result.citations_verified,
            orphan_citations_stripped=result.orphan_citations_stripped,
            node_timings=result.node_timings,
            audio_url=result.audio_url,
            kg_concept_nodes=result.kg_concept_nodes,
            daily_practice_card=result.daily_practice_card,
            live_logistics_events=result.live_logistics_events,
            answer_evidence=(
                None if result.answer_evidence is None else asdict(result.answer_evidence)
            ),
            personalization_provenance=(
                None
                if result.personalization_provenance is None
                else asdict(result.personalization_provenance)
            ),
            guidance_plan=(None if result.guidance_plan is None else asdict(result.guidance_plan)),
            grounding_state=response_grounding_state,
            release_manifest=to_public_manifest_dict(result.release_manifest),
            provenance_manifest=_strict_provenance_manifest(result),
            # Platform copy (support line, safety boundaries, compassion framing)
            # that no longer rides in `response`. This is the live job/sync
            # serializer, so omitting it here drops the copy for every queued chat.
            safety_notices=list(route_meta.get("safety_notices") or []),
            related_clips=list(route_meta.get("related_clips") or []),
            epistemic_category=epistemic_category,
            comprehension_recovery=comprehension_recovery,
        )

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


# ── Job Queue Worker Factory ─────────────────────────────────────────────


async def _release_anon_quota(container, user: dict, reservation_id: str | None) -> None:
    """Give a queued job's quota reservation back when the job failed."""
    if not reservation_id:
        return
    try:
        await container.anon_quota_service.release(user, reservation_id)
    except Exception as exc:
        logger.debug(f"anon quota release failed (non-fatal): {exc}")


async def _claim_anon_quota(container, user: dict, reservation_id: str | None) -> None:
    """Commit a queued job's quota reservation when the job succeeded."""
    if not reservation_id:
        return
    try:
        await container.anon_quota_service.claim(user, reservation_id)
    except Exception as exc:
        logger.debug(f"anon quota claim failed (non-fatal): {exc}")


def chat_request_from_job(request_data: dict) -> ChatRequest:
    """Rebuild the queued job's ChatRequest, including what model_dump() drops.

    The anonymous follow-up hint is a pydantic private attribute, so the endpoint
    sends it beside ``chat_body`` and it is restored here. Found live on 2026-11-14:
    without this the hint never reached the worker and follow-ups were not resolved.
    """
    from app.schemas import ChatRequest

    chat_body = ChatRequest(**request_data.get("chat_body", {}))
    chat_body._followup_hint_user_turn = request_data.get("followup_hint_user_turn")
    return chat_body


async def queue_worker_factory(
    request_data: dict,
    is_stream: bool,
    job_id: str,
) -> dict:
    """Called by JobQueueService workers to execute pipeline jobs.

    Reconstructs orchestrator state from serialized request_data.
    """
    user = request_data.get("user") or {}
    with TenantContext.scope(
        get_tenant_id_from_user(user),
        email=user.get("email") or "",
        user_id=user.get("id") or "",
        corpus_id=explicit_corpus_id_from_user(user),
    ):
        return await _execute_queued_chat_job(request_data, is_stream, job_id, user)


async def _execute_queued_chat_job(
    request_data: dict, is_stream: bool, job_id: str, user: dict
) -> dict:
    from app.dependencies import get_container

    container = get_container()
    chat_body = chat_request_from_job(request_data)
    # Reservation made atomically at the endpoint gate; committed on success
    # (claim) and released when the job fails or is cancelled.
    quota_reservation_id = request_data.get("quota_reservation_id")

    if is_stream:
        from app.stream_orchestrator import ChatStreamRequestOrchestrator

        orch = ChatStreamRequestOrchestrator(container)
        stream_queue: asyncio.Queue = asyncio.Queue()
        pipeline_task = asyncio.create_task(
            orch.coordinator.execute(
                user_msg=chat_body.user_message.strip(),
                preferred_lang=chat_body.language or "en",
                chat_body=chat_body,
                meditation_step=chat_body.meditation_step,
                session_id=chat_body.session_id,
                user=user,
                is_benchmark=False,
                stream_queue=stream_queue,
                job_id=job_id,
            )
        )
        drain_task = asyncio.create_task(
            _drain_stream_to_redis(stream_queue, pipeline_task, job_id, container)
        )
        try:
            await pipeline_task
            await drain_task
            await _claim_anon_quota(container, user, quota_reservation_id)
        except Exception as _e:
            logger.error(f"Queue worker: job {job_id} stream pipeline failed: {_e}")
            await _release_anon_quota(container, user, quota_reservation_id)
            try:
                await drain_task
            except Exception:
                # drain_task typically fails with the same root cause; suppress
                # its exception so the original failure is what propagates.
                logger.debug("Queue worker: drain task also failed for %s", job_id, exc_info=True)
            raise
        return {"job_id": job_id, "status": "streamed"}

    orch = ChatRequestOrchestrator(container)
    try:
        from unittest.mock import MagicMock

        fake_request = MagicMock()
        fake_request.headers.get.return_value = None
        from fastapi import BackgroundTasks

        fake_bg = BackgroundTasks()
        response = await orch.orchestrate(
            fake_request,
            chat_body,
            fake_bg,
            user,
            job_id=job_id,
        )
        await fake_bg()
        await _claim_anon_quota(container, user, quota_reservation_id)
        return _response_to_dict(response)
    except HTTPException as exc:
        await _release_anon_quota(container, user, quota_reservation_id)
        return {"error": exc.detail, "status_code": exc.status_code}
    except Exception as exc:
        logger.error(f"Queue worker: job {job_id} failed: {exc}")
        await _release_anon_quota(container, user, quota_reservation_id)
        return {"error": str(exc)}


async def _record_queue_milestone(redis_client, job_id: str, **fields: float | str) -> None:
    """Persist queue milestones without making stream delivery fail closed."""
    try:
        await redis_client.hset(f"job:{job_id}:meta", mapping=fields)
    except Exception as exc:
        logger.debug("Queue milestone persistence failed for %s: %s", job_id, exc)


async def _drain_stream_to_redis(
    stream_queue: asyncio.Queue,
    pipeline_task: asyncio.Task,
    job_id: str,
    container: ServiceContainer,
) -> None:
    """Drain SSE events from stream_queue into Redis Stream, best-effort.

    The pipeline and drain tasks run concurrently. A completed pipeline can make
    ``stream_queue.empty()`` true for a short interval before its final result is
    observable through ``Task.result()``. Never call ``result()`` from this
    cleanup path without first awaiting the task; otherwise a successful answer
    can be downgraded to a misleading ``Stream drain failed ... Result is not
    set`` warning and the queued SSE client may miss its terminal ``done`` event.
    """
    import json

    r = None
    try:
        if container.job_queue:
            import redis.asyncio as aioredis

            r = aioredis.from_url(settings.redis_url, decode_responses=True)
        stream_key = f"job:stream:{job_id}:events"
        HEARTBEAT_INTERVAL = 5.0
        while True:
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
                    else:
                        get_task.cancel()
                        heartbeat.cancel()
                        try:
                            await get_task
                        except asyncio.CancelledError:
                            pass
                        # A heartbeat is only a progress tick. Keep waiting when
                        # there are no events yet; exiting here could skip tokens
                        # and race the pipeline's terminal result publication.
                        if stream_queue.empty() and not pipeline_task.done():
                            continue
                        if stream_queue.empty():
                            break
                        item = stream_queue.get_nowait()
            except (asyncio.QueueEmpty, ValueError):
                if not pipeline_task.done():
                    continue
                break
            if r:
                payload = json.dumps(item, default=str) if isinstance(item, dict) else item
                try:
                    await r.xadd(stream_key, {"data": payload}, maxlen=1000)
                except Exception as _e:
                    logger.debug("[orchestrator cleanup] suppressed non-critical error: %s", _e)

        if r:
            try:
                # Awaiting is idempotent for an already-finished task and closes
                # the completion-vs-drain race for tasks finishing at this point.
                try:
                    pipeline_result = await pipeline_task
                except asyncio.CancelledError:
                    completion_payload = "__ERROR__"
                except Exception as e:
                    logger.debug("Pipeline task failed in queue worker: %s", e)
                    completion_payload = "__ERROR__"
                else:
                    completion_payload = None
                    # Queued workers drain raw generation chunks directly and
                    # therefore do not pass through ChatStreamRequestOrchestrator
                    # (which emits the authoritative normalized final event).
                    # Always persist that final event here, including cache hits
                    # where the queue contains no text chunks at all.
                    # T1-18 (UX-005): Done event with metadata (citations, labels,
                    # safety notices) is published before final text so clients never
                    # receive final text without authoritative metadata.
                    done_payload = json.dumps(
                        {
                            "event": "done",
                            "data": json.dumps(_stream_done_metadata(pipeline_result)),
                        },
                        ensure_ascii=False,
                    )
                    done_published_at = time.time()
                    await r.xadd(stream_key, {"data": done_payload}, maxlen=1000)
                    await _record_queue_milestone(
                        r,
                        job_id,
                        done_published_at=str(done_published_at),
                        trace_id=str(getattr(pipeline_result, "trace_id", "")),
                    )

                    final_payload = json.dumps(
                        {
                            "event": "final",
                            "data": json.dumps(
                                getattr(pipeline_result, "final_answer", "") or "",
                                ensure_ascii=False,
                            ),
                        },
                        ensure_ascii=False,
                    )
                    final_published_at = time.time()
                    await r.xadd(stream_key, {"data": final_payload}, maxlen=1000)
                    await _record_queue_milestone(
                        r,
                        job_id,
                        final_published_at=str(final_published_at),
                        trace_id=str(getattr(pipeline_result, "trace_id", "")),
                    )

                if completion_payload == "__ERROR__":
                    done_published_at = time.time()
                    await r.xadd(stream_key, {"data": completion_payload}, maxlen=1000)
                    await _record_queue_milestone(
                        r,
                        job_id,
                        done_published_at=str(done_published_at),
                    )
                final_timestamp = locals().get("final_published_at")
                trace_id = str(getattr(locals().get("pipeline_result"), "trace_id", "")) or "-"
                logger.info(
                    "QUEUE_STREAM_CORRELATION job_id=%s trace_id=%s final_published_at_s=%s "
                    "done_published_at_s=%.6f final_to_done_ms=%s",
                    job_id,
                    trace_id,
                    f"{final_timestamp:.6f}" if final_timestamp is not None else "none",
                    done_published_at,
                    f"{(done_published_at - final_timestamp) * 1000:.1f}"
                    if final_timestamp is not None
                    else "none",
                )
                await r.expire(stream_key, max(600, settings.queue_job_ttl))
            finally:
                await r.close()
    except Exception as exc:
        logger.warning(f"Stream drain failed for {job_id}: {exc}")


def _response_to_dict(response) -> dict:
    """Convert ChatResponse to a JSON-serializable dict."""
    import dataclasses

    if hasattr(response, "model_dump"):
        return response.model_dump()
    if hasattr(response, "dict"):
        return response.dict()
    if dataclasses.is_dataclass(response):
        return dataclasses.asdict(response)
    return {"response": str(response)}


def _coerce_citations(citations) -> list[dict]:
    """Coerce citation objects to the `{"url": str, "title": str | None}` shape
    ChatResponse.citations (list[Citation]) expects.

    The graph's main path (`_sanitize_citations` in rag/nodes/generation.py)
    already emits this shape with a real title resolved from the retrieved
    doc's Qdrant payload. This stays defensive for earlier-exit branches
    (e.g. citation_extractor's raw {doc_id, quote, source_url, title, ...}
    dicts, or a bare url string) that can still reach this boundary.

    Entries with no resolvable http(s) URL are dropped — the schema requires
    one, matching the graph's own citation contract.
    """
    from services.attribution import clean_wire_speaker

    if not citations:
        return []
    out: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for c in citations:
        canonical = {}
        if isinstance(c, dict):
            if isinstance(c.get("evidence_id"), str) and c["evidence_id"]:
                canonical = {
                    field: c[field]
                    for field in (
                        "evidence_id",
                        # source_id was dropped at this boundary, so a client could
                        # not tell which source a version number belonged to.
                        "source_id",
                        "source_version",
                        "teacher_id",
                        "chapter",
                        "page_number",
                        "content_hash",
                        "is_verbatim",
                        "start_ms",
                        "end_ms",
                    )
                    if c.get(field) is not None
                }
            source_url = c.get("source_url")
            url = c.get("url")
            title = c.get("title")
            # GURU_DEMO_READINESS F4 §3B.3 item 4: this function -- not
            # rag/nodes/generation.py's _sanitize_citations -- is the one that
            # actually builds the citation dict the job-queue worker persists
            # (app/orchestrator.py:queue_worker_factory -> orchestrate() ->
            # ChatResponse(citations=_coerce_citations(...))). Fixing
            # _sanitize_citations alone left chunk_provenance/speaker null in
            # every real response because THIS narrower rebuild ran after it
            # and discarded them again.
            chunk_provenance = c.get("chunk_provenance") or None
            speaker = clean_wire_speaker(
                c.get("speaker"),
                c.get("speaker_verified") if isinstance(c.get("speaker_verified"), bool) else None,
                c.get("channel") or c.get("channel_name"),
            )
            speaker_verified = (
                c.get("speaker_verified") if isinstance(c.get("speaker_verified"), bool) else None
            )
            timestamp_seconds = c.get("timestamp_seconds")
            if not isinstance(timestamp_seconds, (int, float)) or isinstance(
                timestamp_seconds, bool
            ):
                # start_ms fallback (ms -> s); absent stays absent, never 0:00.
                start_ms = c.get("start_ms")
                timestamp_seconds = (
                    float(start_ms) / 1000.0
                    if isinstance(start_ms, (int, float)) and not isinstance(start_ms, bool)
                    else None
                )
            text_snippet = c.get("text_snippet") or None
            transcript_status = c.get("transcript_status") or None
            # Support labels must survive this rebuild: without them a
            # "Related, not a direct answer" clip is indistinguishable from an
            # answer on the wire (invariant: related clips never read as answers).
            # Type-checked copy: these fields feed the typed Citation model, so a wrong-typed
            # value from a stored/legacy citation must be dropped, not fail validation or
            # silently coerce (e.g. "false" -> True would mislabel a related clip as an answer).
            support = {
                field: c[field]
                for field, kind in (("related", bool), ("is_answer", bool), ("label", str))
                if isinstance(c.get(field), kind)
            }
            asr_artifacts = (
                list(c["asr_artifacts"]) if isinstance(c.get("asr_artifacts"), list) else None
            )
            epistemic_category = classify_citation_epistemic_category(c)
            valid_url: str | None = None
            for cand in (source_url, url):
                if cand and str(cand).startswith(("http://", "https://")):
                    valid_url = str(cand)
                    break
        else:
            valid_url = str(c) if str(c or "").startswith(("http://", "https://")) else None
            title = None
            chunk_provenance = None
            speaker = None
            speaker_verified = None
            timestamp_seconds = None
            text_snippet = None
            transcript_status = None
            asr_artifacts = None
            epistemic_category = classify_citation_epistemic_category({})
            support = {}
        if not valid_url:
            continue
        key = (valid_url, canonical.get("evidence_id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "url": valid_url,
                "title": str(title).strip() if title else None,
                "chunk_provenance": chunk_provenance,
                "speaker": speaker,
                "speaker_verified": speaker_verified,
                "timestamp_seconds": timestamp_seconds,
                "text_snippet": text_snippet,
                "transcript_status": transcript_status,
                "asr_artifacts": asr_artifacts,
                "epistemic_category": epistemic_category,
                **canonical,
                **support,
            }
        )
    return out


_PUBLIC_PROVENANCE_FIELDS = frozenset(
    {
        "text",
        "band",
        "score",
        "source_url",
        "source_segment_id",
        "entity_ids",
        "relation",
        "hop",
        "confidence",
        "ontology_version",
        "rights_status",
        "channel",
        "corroborated",
    }
)


def _public_provenance_context(context: dict) -> dict:
    """Return only bounded, user-visible provenance fields.

    Provenance is intentionally useful in the UI, but it is not a general state
    dump. Keep this projection allowlisted so a future retrieval or memory
    adapter cannot accidentally stream ``memory_context``, attachment text,
    prompts, safety state, or other private fields to the browser.
    """
    public_bands = {}
    bands = context.get("bands")
    if isinstance(bands, dict):
        for band, items in bands.items():
            if not isinstance(band, str) or not isinstance(items, list):
                continue
            public_items = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                public_items.append(
                    {key: value for key, value in item.items() if key in _PUBLIC_PROVENANCE_FIELDS}
                )
            public_bands[band] = public_items
    entities = context.get("entities_touched", [])
    if not isinstance(entities, list):
        entities = []
    return {
        "bands": public_bands,
        "total_tokens": context.get("total_tokens", 0),
        "evidence_count": context.get("evidence_count", 0),
        "entities_touched": [str(value) for value in entities if value][:64],
    }


def _provenance_manifest_for_result(result) -> dict | None:
    """Project retrieval evidence into a public compliance manifest contract."""
    context = getattr(result, "provenance_context", None)
    if not isinstance(context, dict) or not context.get("evidence_count"):
        return None
    public_context = _public_provenance_context(context)
    return {
        "manifest_id": getattr(result, "trace_id", None),
        "model_name": getattr(result, "model_used", None),
        "model_provider": getattr(result, "model_provider", None),
        "metadata": {
            "provenance_context": public_context,
            "evidence_count": public_context.get("evidence_count"),
            "entities_touched": public_context.get("entities_touched", []),
        },
    }


def _strict_provenance_manifest(result) -> AIProvenanceManifest | None:
    """Same projection as `_provenance_manifest_for_result`, as a real model.

    `ChatResponse.provenance_manifest` is typed `AIProvenanceManifest | None`
    (the strict EU-AI-Act-shaped model); `_provenance_manifest_for_result`'s
    dict return is the deliberately loose `ai_provenance` twin (see
    app/api/chat.py) and stays a dict for that field and for the raw
    JSON-dict site in `_stream_done_metadata` below. Every key this dict
    carries maps onto a real top-level field on AIProvenanceManifest
    (manifest_id, model_name, model_provider, metadata); every field the
    model declares beyond those has its own sensible default (artifact_id
    uuid, TEXT_CHAT modality, current timestamp, etc.), so no compliance
    field is misrepresented -- it's simply left at its documented default.
    """
    projected = _provenance_manifest_for_result(result)
    if projected is None:
        return None
    return AIProvenanceManifest(**projected)


def _stream_done_metadata(result) -> dict:
    """Return the JSON-safe completion metadata shared by direct and queued SSE."""
    fields = build_public_answer_fields(result)
    coerced_citations = _coerce_citations(result.citations)
    grounding_state = grounding_state_for(result)
    route_meta = getattr(result, "route_metadata", None) or {}
    epistemic_category = classify_chat_epistemic_category(
        grounding_state=grounding_state,
        route_decision=getattr(result, "route_decision", None),
        route_metadata=route_meta,
        citations=coerced_citations,
        citations_verified=getattr(result, "citations_verified", None),
        verification=getattr(result, "verification", None),
        blocked=bool(getattr(result, "blocked", False)),
    )
    raw_recovery = route_meta.get("comprehension_recovery")
    comprehension_recovery = raw_recovery if isinstance(raw_recovery, dict) else None
    fields.update(
        {
            "citations": coerced_citations,
            "grounding_state": grounding_state,
            "release_manifest": to_public_manifest_dict(
                getattr(result, "release_manifest", None)
            ).model_dump(),
            "provenance_manifest": _provenance_manifest_for_result(result),
            "related_clips": list(route_meta.get("related_clips") or []),
            "epistemic_category": epistemic_category,
            "comprehension_recovery": comprehension_recovery,
        }
    )
    return fields


_TURN_REDIS: Any = None


def _turn_counter_redis() -> Any:
    """One pooled client for the per-turn counter (it used to build, connect, AUTH and close
    a fresh client on every non-incognito chat: a TCP handshake plus AUTH/SELECT per turn)."""
    global _TURN_REDIS
    if _TURN_REDIS is None:
        import redis.asyncio as aredis

        _TURN_REDIS = aredis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
    return _TURN_REDIS


async def _increment_turn_counter(user_id: str) -> None:
    """Increment the Redis turn counter for batched layered memory processing."""
    import json
    import time

    try:
        r = _turn_counter_redis()
        key = f"turn_counter:{user_id}"
        data = await r.get(key)
        if data:
            parsed = json.loads(data)
            parsed["count"] = parsed.get("count", 0) + 1
            parsed["last_ts"] = time.time()
        else:
            parsed = {"count": 1, "last_ts": time.time()}
        await r.set(key, json.dumps(parsed), ex=7200)
    except Exception:
        logger.debug("Redis frequency counter write failed (non-critical)", exc_info=True)
