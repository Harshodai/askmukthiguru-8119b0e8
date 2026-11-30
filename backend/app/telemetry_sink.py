from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Optional

import redis.asyncio as Redis

from app.config import get_settings
from app.dependencies import get_container
from supabase import Client, create_client

try:
    from postgrest.exceptions import APIError as _PostgrestAPIError
except ImportError:  # pragma: no cover
    _PostgrestAPIError = RuntimeError

logger = logging.getLogger(__name__)
settings = get_settings()


@dataclass
class QueryTrace:
    """Telemetry trace for a single query — groups all observability fields."""

    # Identity
    query_id: str = ""
    session_id: str = ""
    user_id: str = ""
    query_text: str = ""
    model: str = ""

    # Timing & status
    latency_ms: int = 0
    status: str = ""
    created_at: str = ""
    ttft_ms: Optional[int] = None
    tokens_per_second: Optional[float] = None

    # Response
    response_text: Optional[str] = None
    # Callers pass PipelineResult/ChatResult.citations verbatim, which are
    # `{"url": str, "title": str | None}` dicts (see ChatEngine._coerce_citations)
    # or, on earlier code paths, plain URL strings — never bare list[str].
    citations: Optional[list[Any]] = None

    # Quality scores
    # None = not measured. A 1.0 default wrote fabricated perfect scores into
    # chat_responses for every path that never ran a verifier.
    faithfulness: Optional[float] = None
    answer_relevancy: Optional[float] = None
    context_precision: Optional[float] = None
    context_recall: Optional[float] = None
    hallucination_flag: bool = False
    confidence_score: Optional[float] = None
    judge_reasoning: str = ""

    # Pipeline metadata
    retrieval_metadata: Optional[dict[str, Any]] = None
    spans: Optional[list[dict[str, Any]]] = None
    trigger_events: Optional[list[dict[str, Any]]] = None
    safety_events: Optional[list[dict[str, Any]]] = None

    # Provider & routing
    provider: Optional[str] = None
    route_decision: Optional[str] = None
    cache_hit: Optional[bool] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    cost_estimate: Optional[float] = None

    # Evaluation & compliance
    evaluation_trace: Optional[dict[str, Any]] = None
    assistant_slug: Optional[str] = None
    citations_verified: Optional[bool] = None
    orphan_citations_stripped: Optional[bool] = None


from app.metrics import TELEMETRY_SINK_WRITES  # noqa: E402


class SupabaseTelemetrySink:
    """Telemetry sink for writing RAG metrics and trace spans to Supabase via Redis Streams."""

    _invalidation_sem = asyncio.Semaphore(3)
    _invalidation_executor = ThreadPoolExecutor(max_workers=3)

    def __init__(self):
        self.url = settings.supabase_url
        self.key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", settings.supabase_key)
        self.client: Client | None = None
        self.redis_url = getattr(settings, "redis_url", None)
        self.redis = None
        # Streak length, not a total: a sink that failed once an hour ago and a
        # sink that has never written are different problems.
        self._consecutive_write_failures = 0

        if self.url and self.key:
            try:
                self.client = create_client(self.url, self.key)
                logger.info("SupabaseTelemetrySink client initialized successfully.")
            except Exception as e:
                logger.error(f"Failed to initialize Supabase client in telemetry sink: {e}")
        else:
            logger.warning("Supabase URL or Key missing. SupabaseTelemetrySink is disabled.")

        if self.redis_url:
            try:
                self.redis = Redis.from_url(
                    self.redis_url,
                    socket_connect_timeout=5,
                    socket_timeout=10,
                    retry_on_timeout=True,
                    health_check_interval=30,
                )
                logger.info("SupabaseTelemetrySink Redis connection initialized.")
            except Exception as e:
                logger.warning(f"SupabaseTelemetrySink: Failed to initialize Redis connection: {e}")

    def _sync_insert(self, table: str, payload: Any):
        """Perform a synchronous insert using the Supabase client."""
        if not self.client:
            return
        try:
            self.client.table(table).insert(payload).execute()
        except Exception as e:
            logger.error(f"Failed to insert into {table}: {e}")

    def _coerce_uuid(self, val: Any) -> Optional[str]:
        if not val:
            return None
        val_str = str(val).strip()
        try:
            return str(uuid.UUID(val_str))
        except ValueError:
            return str(uuid.uuid5(uuid.NAMESPACE_DNS, val_str))

    def _coerce_int(self, val: Any) -> Optional[int]:
        """Round a numeric to int for an INTEGER column, or drop it if unusable.

        Postgres rejects a float for an integer column outright, and the whole
        row is lost. Measured live 2026-09-17:
            invalid input syntax for type integer: "108.43"
        killed a `chat_responses` insert. That matters more than one missing
        row: `scripts/ops/hallucination_anomaly.py` reads this table, so an
        insert failure makes the anomaly job read "no hallucinations" when the
        truth is "no data" -- the sink's own error message says exactly this.
        Coercing at the sink covers every caller, rather than trusting each one
        to pass a pre-rounded millisecond value.
        """
        if val is None or isinstance(val, bool):
            return None
        try:
            return int(round(float(val)))
        except (TypeError, ValueError):
            logger.warning("Telemetry: dropping non-numeric integer field value %r", val)
            return None

    def _stable_child_id(self, query_id: str, logical: str) -> str:
        """Deterministic UUID for a trace child row, derived from the parent
        trace id plus a logical event identity (e.g. 'response'). The worker is
        at-least-once, so a re-processed telemetry message must not create a
        second row: a stable id + upsert makes the write idempotent, unlike the
        previous per-attempt uuid4() which duplicated on every replay."""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{query_id}:{logical}"))

    async def log_query_trace(self, trace: QueryTrace) -> None:
        """
        Serialize trace data and append to Redis Stream.
        Falls back to direct DB insert if Redis is unavailable.
        """
        query_id = self._coerce_uuid(trace.query_id) or str(uuid.uuid4())
        session_id = self._coerce_uuid(trace.session_id)
        user_id = self._coerce_uuid(trace.user_id)

        payload_dict = {
            "query_id": query_id,
            "session_id": session_id,
            "user_id": user_id,
            "query_text": trace.query_text,
            "model": trace.model,
            "latency_ms": self._coerce_int(trace.latency_ms),
            "status": trace.status,
            "created_at": trace.created_at,
            "response_text": trace.response_text,
            "citations": trace.citations,
            "faithfulness": trace.faithfulness,
            "answer_relevancy": trace.answer_relevancy,
            "context_precision": trace.context_precision,
            "context_recall": trace.context_recall,
            "hallucination_flag": trace.hallucination_flag,
            "confidence_score": trace.confidence_score,
            "judge_reasoning": trace.judge_reasoning,
            "retrieval_metadata": trace.retrieval_metadata,
            "spans": trace.spans,
            "trigger_events": trace.trigger_events,
            "safety_events": trace.safety_events,
            "provider": trace.provider,
            "route_decision": trace.route_decision,
            "cache_hit": trace.cache_hit,
            "ttft_ms": self._coerce_int(trace.ttft_ms),
            "tokens_per_second": trace.tokens_per_second,
            "prompt_tokens": self._coerce_int(trace.prompt_tokens),
            "completion_tokens": self._coerce_int(trace.completion_tokens),
            "cost_estimate": trace.cost_estimate,
            "evaluation_trace": trace.evaluation_trace,
            "assistant_slug": trace.assistant_slug,
            "citations_verified": trace.citations_verified,
            "orphan_citations_stripped": trace.orphan_citations_stripped,
        }

        # Sanitize once via the shared helper; the Redis path serializes the
        # scrubbed payload, and the direct-insert fallback reuses the same helper.
        payload_dict = self._scrub_payload_dict(payload_dict)

        if trace.hallucination_flag:
            await self._invalidate_semantic_cache_if_flagged(
                trace.hallucination_flag, trace.query_text
            )

        if self.redis:
            try:
                serialized_payload = json.dumps(payload_dict, default=str)
                await self.redis.xadd("telemetry:stream", {"payload": serialized_payload})
                logger.debug(f"Queued query trace {query_id} into Redis Stream 'telemetry:stream'.")
                return
            except Exception as e:
                logger.warning(
                    f"Failed to queue trace to Redis Stream: {e}. Falling back to direct DB insert."
                )

        # Fallback to direct insertion
        await self.log_query_trace_direct(payload_dict)

    async def _invalidate_semantic_cache_if_flagged(
        self, hallucination_flag: bool, query_text: Optional[str]
    ) -> None:
        """Invalidate the semantic cache entry when a response is flagged.

        Triggered by the LLM self-verification layer (hallucination_flag=True) or
        by a downstream thumbs-down feedback handler. Delegates to the adapter's
        own ``invalidate_by_query`` so all ID generation, Qdrant deletion, and
        Redis-key deletion stay encapsulated inside ``SemanticCacheAdapter``.
        """
        if not hallucination_flag or not query_text:
            return
        try:
            container = get_container()
            adapter = getattr(container, "semantic_cache", None)
            if adapter is None or not getattr(adapter, "is_available", False):
                return
            async with self._invalidation_sem:
                loop = asyncio.get_running_loop()
                future = loop.run_in_executor(
                    self._invalidation_executor,
                    adapter.invalidate_by_query,
                    query_text,
                    5.0,
                )
                try:
                    await asyncio.wait_for(asyncio.shield(future), timeout=10.0)
                except TimeoutError:
                    logger.warning(
                        "Semantic cache invalidation timed out; awaiting worker cleanup..."
                    )
                    try:
                        await asyncio.wait_for(future, timeout=10.0)
                    except TimeoutError:
                        logger.error(
                            "Semantic cache invalidation worker hung after extended timeout"
                        )
        except Exception as e:
            logger.warning(f"Semantic cache invalidation for flagged query failed: {e}")

    @staticmethod
    def _scrub_value(value: Any, scrub) -> Any:
        """Recursively scrub string leaves inside a JSON-shaped value.

        Preserves dict/list structure and non-string leaves (numbers, bools,
        None); only str values get PIIScrubber.scrub applied.
        """
        if isinstance(value, str):
            return scrub(value) if value else value
        if isinstance(value, dict):
            return {k: SupabaseTelemetrySink._scrub_value(v, scrub) for k, v in value.items()}
        if isinstance(value, list):
            return [SupabaseTelemetrySink._scrub_value(v, scrub) for v in value]
        return value

    @staticmethod
    def _scrub_payload_dict(payload_dict: dict) -> dict:
        """Idempotently sanitize free-text fields in a trace payload dict.

        Reuses the shared PIIScrubber so direct callers and replayed records
        get the same field-level redaction as the Redis Stream path. Beyond
        the top-level query/response/judge text, evaluation_trace,
        retrieval_metadata, spans, trigger_events, and safety_events can all
        carry free-text (source excerpts, span attributes, guardrail reasons)
        that may echo user input -- scrubbed recursively, structure preserved.
        """
        from app.telemetry_db import PIIScrubber

        scrubbed = dict(payload_dict)
        for key in ("query_text", "response_text", "judge_reasoning"):
            value = scrubbed.get(key)
            if value:
                scrubbed[key] = PIIScrubber.scrub(value)
        for key in (
            "evaluation_trace",
            "retrieval_metadata",
            "spans",
            "trigger_events",
            "safety_events",
        ):
            value = scrubbed.get(key)
            if value:
                scrubbed[key] = SupabaseTelemetrySink._scrub_value(value, PIIScrubber.scrub)
        return scrubbed

    async def log_query_trace_direct(self, payload_dict: dict) -> bool:
        """
        Asynchronously write telemetry data into all relevant Supabase tables.
        This runs in an executor to avoid blocking the main async loop.
        """
        if not self.client:
            logger.debug("SupabaseTelemetrySink is disabled, skipping log.")
            return False

        # Normalize the payload through the shared sanitizer before unpacking,
        # so direct callers and replayed records scrub query/response text.
        p = self._scrub_payload_dict(payload_dict)
        query_id = self._coerce_uuid(p.get("query_id")) or str(uuid.uuid4())
        # Local aliases from payload so the rest of the code can keep using the flat names
        session_id = self._coerce_uuid(p.get("session_id"))
        user_id = self._coerce_uuid(p.get("user_id"))
        query_text = p.get("query_text")
        model = p.get("model")
        latency_ms = self._coerce_int(p.get("latency_ms"))
        status = p.get("status")
        created_at = p.get("created_at")
        response_text = p.get("response_text")
        citations = p.get("citations")
        faithfulness = p.get("faithfulness")
        answer_relevancy = p.get("answer_relevancy")
        context_precision = p.get("context_precision")
        context_recall = p.get("context_recall")
        hallucination_flag = p.get("hallucination_flag", False)
        confidence_score = p.get("confidence_score")
        judge_reasoning = p.get("judge_reasoning", "")
        assistant_slug = p.get("assistant_slug")
        provider = p.get("provider")
        route_decision = p.get("route_decision")
        cache_hit = p.get("cache_hit")
        ttft_ms = self._coerce_int(p.get("ttft_ms"))
        tokens_per_second = p.get("tokens_per_second")
        prompt_tokens = self._coerce_int(p.get("prompt_tokens"))
        completion_tokens = self._coerce_int(p.get("completion_tokens"))
        cost_estimate = p.get("cost_estimate")
        evaluation_trace = p.get("evaluation_trace")
        citations_verified = p.get("citations_verified")
        orphan_citations_stripped = p.get("orphan_citations_stripped")
        retrieval_metadata = p.get("retrieval_metadata")
        spans = p.get("spans")
        trigger_events = p.get("trigger_events")
        safety_events = p.get("safety_events")

        # Prepare Payloads
        # 1. chat_queries
        query_payload = {
            "id": query_id,
            "session_id": session_id,
            "user_id": user_id,
            "query_text": query_text,
            "model": model,
            "latency_ms": latency_ms,
            "status": status,
            "created_at": created_at,
            "prompt_tokens": prompt_tokens or 0,
            "completion_tokens": completion_tokens or 0,
            "cost_estimate": cost_estimate or 0.0,
            "provider": provider,
            "route_decision": route_decision,
            "cache_hit": cache_hit,
            "ttft_ms": ttft_ms,
            "tokens_per_second": tokens_per_second,
            "assistant_slug": assistant_slug,
        }
        query_payload = {k: v for k, v in query_payload.items() if v is not None}

        # 2. chat_responses — deterministic id so worker replays (at-least-once)
        # upsert the same row instead of inserting a duplicate every attempt.
        response_payload = None
        if response_text is not None:
            response_payload = {
                "id": self._stable_child_id(query_id, "response"),
                "query_id": query_id,
                "response_text": response_text,
                "citations": citations or [],
                "faithfulness": faithfulness,
                "answer_relevancy": answer_relevancy,
                "context_precision": context_precision,
                "context_recall": context_recall,
                "hallucination_flag": hallucination_flag,
                "confidence": confidence_score,
                "judge_reasoning": judge_reasoning,
                "evaluation_trace": evaluation_trace or {},
                "citations_verified": citations_verified,
                "orphan_citations_stripped": orphan_citations_stripped,
                "created_at": created_at,
            }

        # 3. retrieval_events
        retrieval_payload = None
        if retrieval_metadata:
            retrieval_payload = {
                "query_id": query_id,
                "source_docs": retrieval_metadata.get("source_docs", []),
                "scores": retrieval_metadata.get("scores", []),
                "top_k": self._coerce_int(retrieval_metadata.get("top_k", 0)),
                "retrieval_hit": retrieval_metadata.get("hit", False),
            }

        # 4. trace_spans
        span_payloads = []
        if spans:
            for span in spans:
                span_payloads.append(
                    {
                        "query_id": query_id,
                        # DB column is `name` (original schema). main.py uses `span_name` key
                        # in intermediate dicts — normalize here before DB write.
                        "name": span.get("span_name") or span.get("name") or "unknown",
                        "start_ms": self._coerce_int(span.get("start_ms", 0)),
                        "duration_ms": self._coerce_int(span.get("duration_ms", 0)),
                        # attributes column added by migration 20260601090000
                        "attributes": span.get("attributes") or {},
                    }
                )

        # 5. trigger_events
        trigger_payloads = []
        if trigger_events:
            for te in trigger_events:
                trigger_payloads.append(
                    {
                        "query_id": query_id,
                        "trigger_name": te.get("name")
                        or te.get("trigger_name")
                        or te.get("type")
                        or "unknown",
                        "metadata": te.get("metadata", {}),
                        "created_at": created_at,
                    }
                )

        # 6. safety_events
        safety_payloads = []
        if safety_events:
            for se in safety_events:
                safety_payloads.append(
                    {
                        "query_id": query_id,
                        "rule": se.get("event_type") or "guardrail",
                        "severity": se.get("decision"),
                        "action": se.get("decision"),
                        "details": {"reason": se.get("reason")},
                        "created_at": created_at,
                    }
                )

        # Execute inserts in the executor
        def do_inserts():
            try:
                # Insert session dependency if active
                if session_id:
                    session_payload = {
                        "id": session_id,
                        "user_id": user_id,
                        "started_at": created_at,
                    }
                    try:
                        self.client.table("chat_sessions").upsert(session_payload).execute()
                    except Exception as e:
                        logger.warning(f"Upserting session failed in sink (non-fatal): {e}")

                # 1. Insert chat_queries
                self.client.table("chat_queries").upsert(query_payload).execute()

                # 2. Insert chat_responses (upsert on stable id — idempotent on replay)
                if response_payload:
                    self.client.table("chat_responses").upsert(response_payload).execute()

                # 3. Insert retrieval_events
                if retrieval_payload:
                    # Clean payload keys if needed to match DB schema (e.g. check for chunk_ids if present)
                    self.client.table("retrieval_events").insert(retrieval_payload).execute()

                # 4. Insert trace_spans
                if span_payloads:
                    self.client.table("trace_spans").insert(span_payloads).execute()

                # 5. Insert trigger_events
                if trigger_payloads:
                    try:
                        self.client.table("trigger_events").insert(trigger_payloads).execute()
                    except Exception as e:
                        if "metadata" in str(e) or "payload" in str(e):
                            try:
                                fallback_payloads = []
                                for tp in trigger_payloads:
                                    if "metadata" in tp:
                                        fallback_payloads.append(
                                            {
                                                "query_id": tp["query_id"],
                                                "trigger_name": tp["trigger_name"],
                                                "trigger_type": "event",
                                                "payload": tp["metadata"],
                                                "created_at": tp["created_at"],
                                            }
                                        )
                                    else:
                                        fallback_payloads.append(
                                            {
                                                "query_id": tp["query_id"],
                                                "trigger_name": tp["trigger_name"],
                                                "metadata": tp.get("payload", {}),
                                                "created_at": tp["created_at"],
                                            }
                                        )
                                self.client.table("trigger_events").insert(
                                    fallback_payloads
                                ).execute()
                            except Exception as e2:
                                logger.warning(f"Trigger events insert failed with fallback: {e2}")
                        else:
                            logger.warning(f"Trigger events insert failed: {e}")

                # 6. Insert safety_events
                if safety_payloads:
                    try:
                        self.client.table("safety_events").insert(safety_payloads).execute()
                    except Exception:
                        try:
                            fallback_payloads = []
                            for sp in safety_payloads:
                                excerpt_val = ""
                                if "details" in sp and isinstance(sp["details"], dict):
                                    excerpt_val = sp["details"].get("reason", "")
                                fallback_payloads.append(
                                    {
                                        "query_id": sp["query_id"],
                                        "type": sp.get("rule", "guardrail"),
                                        "severity": sp.get("severity"),
                                        "excerpt": excerpt_val,
                                        "created_at": sp.get("created_at"),
                                    }
                                )
                            self.client.table("safety_events").insert(fallback_payloads).execute()
                        except Exception as e2:
                            logger.warning(f"Safety events insert failed with fallback: {e2}")

                # 7. Insert telemetry_events (non-blocking — powers TelemetryPage filters)
                telemetry_event_payloads: list[dict[str, Any]] = []
                last_msg_id = (
                    response_payload["id"] if isinstance(response_payload, dict) else query_id
                )
                common_tags = {
                    "model": model or "unknown",
                    "provider": provider or "",
                    "route_decision": route_decision or "",
                }
                if latency_ms is not None:
                    telemetry_event_payloads.append(
                        {
                            "user_id": user_id,
                            "session_id": session_id,
                            "user_message_id": query_id,
                            "last_message_id": last_msg_id,
                            "metric_type": "ai_response_time",
                            "metric_value": float(latency_ms),
                            "tags": common_tags,
                            "created_at": created_at,
                        }
                    )
                total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)
                if total_tokens > 0:
                    telemetry_event_payloads.append(
                        {
                            "user_id": user_id,
                            "session_id": session_id,
                            "user_message_id": query_id,
                            "last_message_id": last_msg_id,
                            "metric_type": "token_usage",
                            "metric_value": float(total_tokens),
                            "tags": {
                                **common_tags,
                                "prompt_tokens": int(prompt_tokens or 0),
                                "completion_tokens": int(completion_tokens or 0),
                                "cost_estimate": float(cost_estimate or 0.0),
                            },
                            "created_at": created_at,
                        }
                    )
                _stage_map = {
                    "embed": "embed_latency",
                    "embedding": "embed_latency",
                    "retrieve": "retrieval_latency",
                    "retrieval": "retrieval_latency",
                    "rerank": "rerank_latency",
                    "reranking": "rerank_latency",
                    "generate": "llm_latency",
                    "llm": "llm_latency",
                    "judge": "judge_latency",
                    "evaluate": "judge_latency",
                    "guardrail_in": "guardrails_in",
                    "input_guardrail": "guardrails_in",
                    "guardrail_out": "guardrails_out",
                    "output_guardrail": "guardrails_out",
                }
                for sp in span_payloads:
                    sp_name = str(sp.get("name") or "").lower()
                    mapped_metric = _stage_map.get(sp_name)
                    if mapped_metric and sp.get("duration_ms") is not None:
                        telemetry_event_payloads.append(
                            {
                                "user_id": user_id,
                                "session_id": session_id,
                                "user_message_id": query_id,
                                "last_message_id": last_msg_id,
                                "metric_type": mapped_metric,
                                "metric_value": float(sp["duration_ms"]),
                                "tags": {**common_tags, "span": sp_name},
                                "created_at": created_at,
                            }
                        )
                if telemetry_event_payloads:
                    try:
                        self.client.table("telemetry_events").insert(
                            telemetry_event_payloads
                        ).execute()
                    except (
                        _PostgrestAPIError,
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                    ) as te_err:
                        if user_id is not None:
                            try:
                                anon_rows = [
                                    {**row, "user_id": None} for row in telemetry_event_payloads
                                ]
                                self.client.table("telemetry_events").insert(anon_rows).execute()
                            except (
                                _PostgrestAPIError,
                                OSError,
                                RuntimeError,
                                ValueError,
                                TypeError,
                            ) as te_retry_err:
                                logger.debug(f"telemetry_events insert skipped: {te_retry_err}")
                        else:
                            logger.debug(f"telemetry_events insert skipped: {te_err}")

                TELEMETRY_SINK_WRITES.labels(outcome="ok").inc()
                self._consecutive_write_failures = 0
                logger.info(
                    f"Successfully logged query trace {query_id} to Supabase via Telemetry Sink."
                )
                return True
            except Exception as e:
                TELEMETRY_SINK_WRITES.labels(outcome="error").inc()
                self._consecutive_write_failures += 1
                if self._consecutive_write_failures in (1, 10, 100) or (
                    self._consecutive_write_failures % 500 == 0
                ):
                    logger.error(
                        "Telemetry Sink insert failed (%d consecutive): %s — "
                        "downstream hallucination alerting reads these rows and "
                        "will read empty while this persists",
                        self._consecutive_write_failures,
                        e,
                    )
                return False

        # Run in executor. asyncio.to_thread (not raw loop.run_in_executor)
        # is required here -- found 2026-09-18 ruthless audit (AMK-F-002):
        # run_in_executor does NOT propagate contextvars into the worker
        # thread, so the correlation_id set on the calling request's context
        # was silently absent from every log line do_inserts emits on
        # failure, making a telemetry write error unattributable to any
        # request. to_thread copies the context, run_in_executor does not.
        return await asyncio.to_thread(do_inserts)


def _stream_id_key(stream_id: str | bytes) -> tuple[int, int]:
    """Orderable form of a Redis stream id ("<ms>-<seq>"); (-1, -1) when unparseable."""
    text = stream_id.decode("utf-8") if isinstance(stream_id, bytes) else str(stream_id)
    ms, _, seq = text.partition("-")
    try:
        return int(ms), int(seq or 0)
    except ValueError:
        return -1, -1


async def _advance_stream_cursor(redis: Any, key: str, new_id: str) -> str:
    """Store ``new_id`` only if it is ahead of the stored cursor; return the furthest cursor.

    Two consumers overlapping during a deploy used to interleave plain SETs and move the stored
    cursor backwards. The caller continues from the returned id, so an overlapping consumer
    also skips what the other one already handled. GET then SET is two round trips, not atomic:
    a race can still lose one advance, which only re-delivers a batch, never skips one.
    """
    stored = await redis.get(key)
    if stored is not None and _stream_id_key(stored) >= _stream_id_key(new_id):
        return stored.decode("utf-8") if isinstance(stored, bytes) else str(stored)
    await redis.set(key, new_id)
    return new_id


class TelemetryWorker:
    """Background worker to consume telemetry events from Redis Stream and write to Supabase."""

    def __init__(self, sink: SupabaseTelemetrySink):
        self.sink = sink
        self.running = False
        self._task = None

    def start(self):
        if not self.running:
            self.running = True
            self._task = asyncio.create_task(self._loop())
            logger.info("Telemetry background worker started.")

    def stop(self):
        self.running = False
        if self._task:
            self._task.cancel()
            logger.info("Telemetry background worker stopped.")

    async def _loop(self):
        logger.info("Starting telemetry consumer loop from 'telemetry:stream'...")
        # Idle cost matters on Railway (every Redis round trip is "activity"): the cursor
        # is read from Redis once, then tracked in memory, and the blocking read waits up
        # to telemetry_worker_block_ms (returns at once when a message arrives). Before:
        # GET + XREAD(5 s) + sleep(1 s) per 6 s idle cycle; now one XREAD per wait.
        block_ms = int(getattr(settings, "telemetry_worker_block_ms", 8000))
        cursor: str | None = None
        while self.running:
            try:
                if not self.sink.redis or not self.sink.client:
                    await asyncio.sleep(5)
                    continue

                if cursor is None:
                    cursor = await self.sink.redis.get("telemetry:stream:last_id") or "0-0"
                    if isinstance(cursor, bytes):
                        cursor = cursor.decode("utf-8")
                last_id = cursor

                read_started = time.monotonic()
                streams = await self.sink.redis.xread(
                    {"telemetry:stream": last_id}, count=10, block=block_ms
                )
                if streams:
                    write_failed = False
                    batch_processed = False
                    for _, messages in streams:
                        for msg_id, data in messages:
                            payload_str = data.get(b"payload")
                            if payload_str:
                                try:
                                    payload = json.loads(payload_str.decode("utf-8"))
                                except Exception as parse_err:
                                    logger.error(
                                        f"Worker failed to process telemetry message {msg_id}: {parse_err}"
                                    )
                                else:
                                    try:
                                        # A failed write must remain at the head of the
                                        # unacknowledged stream range for a later retry.
                                        persisted = await self.sink.log_query_trace_direct(payload)
                                    except (
                                        OSError,
                                        RuntimeError,
                                        ValueError,
                                        TypeError,
                                        TimeoutError,
                                        ConnectionError,
                                        LookupError,
                                    ) as write_err:
                                        logger.error(
                                            "Worker failed to persist telemetry message %s: %s",
                                            msg_id,
                                            write_err,
                                        )
                                        persisted = False
                                    if persisted is not True:
                                        logger.warning(
                                            "Telemetry message %s remains pending after write failure",
                                            msg_id,
                                        )
                                        write_failed = True
                                        break

                            # Update last processed ID
                            if write_failed:
                                break
                            last_id = (
                                msg_id.decode("utf-8") if isinstance(msg_id, bytes) else msg_id
                            )
                            cursor = await _advance_stream_cursor(
                                self.sink.redis, "telemetry:stream:last_id", last_id
                            )
                            batch_processed = True
                        if write_failed:
                            break
                    if write_failed:
                        await asyncio.sleep(5)
                        continue
                    if batch_processed:
                        # Do not trim until every item returned in this batch has
                        # been handled; otherwise a later failed item could be lost.
                        await self.sink.redis.xtrim(
                            "telemetry:stream", maxlen=1000, approximate=True
                        )
                elif time.monotonic() - read_started < 0.1:
                    # A "blocking" read that returned at once (server ignored BLOCK, test
                    # double): never spin.
                    await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in telemetry consumer loop: {e}")
                # Try to reconnect Redis if connection was lost
                if self.sink.redis:
                    try:
                        await self.sink.redis.ping()
                    except Exception:
                        logger.warning("Redis connection lost, attempting to reconnect...")
                        try:
                            self.sink.redis = Redis.from_url(
                                self.sink.redis_url,
                                socket_connect_timeout=5,
                                socket_timeout=10,
                                retry_on_timeout=True,
                                health_check_interval=30,
                            )
                            logger.info("Redis reconnected successfully")
                        except Exception as reconnect_err:
                            logger.error(f"Failed to reconnect Redis: {reconnect_err}")
                await asyncio.sleep(5)


if __name__ == "__main__":
    # Exercises _scrub_payload_dict against representative local data only --
    # never initializes Supabase/Redis clients or touches external services.
    sample = {
        "query_text": "My email is seeker@example.com, call me at 555-123-4567",
        "response_text": "Reach out at guide@ashram.org for guidance.",
        "judge_reasoning": "Contains phone 555-987-6543, otherwise faithful.",
        "evaluation_trace": {"note": "flagged by user@test.com", "score": 0.8},
        "retrieval_metadata": {"source_docs": ["doc about aadhaar 1234 5678 9012"]},
        "spans": [{"name": "generate", "attributes": {"detail": "email test@x.com"}}],
        "trigger_events": [{"metadata": {"reason": "contact 999-888-7777"}}],
        "safety_events": [{"details": {"reason": "user wrote foo@bar.com"}}],
        "unaffected_number": 42,
    }
    scrubbed = SupabaseTelemetrySink._scrub_payload_dict(sample)
    assert "[EMAIL]" in scrubbed["query_text"] and "[PHONE]" in scrubbed["query_text"]
    assert "[EMAIL]" in scrubbed["response_text"]
    assert "[PHONE]" in scrubbed["judge_reasoning"]
    assert "[EMAIL]" in scrubbed["evaluation_trace"]["note"]
    assert scrubbed["evaluation_trace"]["score"] == 0.8  # non-string leaves untouched
    assert "[ID_NUMBER]" in scrubbed["retrieval_metadata"]["source_docs"][0]
    assert "[EMAIL]" in scrubbed["spans"][0]["attributes"]["detail"]
    assert "[PHONE]" in scrubbed["trigger_events"][0]["metadata"]["reason"]
    assert "[EMAIL]" in scrubbed["safety_events"][0]["details"]["reason"]
    assert scrubbed["unaffected_number"] == 42
    print("telemetry_sink._scrub_payload_dict OK")
