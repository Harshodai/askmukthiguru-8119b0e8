"""Mukthi Guru — Pipeline Coordinator (thin)

The pipeline is composed of pure-function Stages (see ``app.pipeline.stages``).
``execute()`` builds a ``PipelineContext``, runs the stage chain via
``StageRunner``, and returns the result. Stage method bodies were extracted
verbatim into the stage classes — this file retains only:

  * the public ``execute()`` entrypoint (signature unchanged so
    ``orchestrator.py`` / ``stream_orchestrator.py`` need no changes)
  * private helpers stages reach through ``ctx.coordinator``:
    ``_check_vector_cache``, ``_ensure_vector_cache``, ``_embed_query``,
    ``_is_circuit_open``, ``_circuit_open_result``,
    ``_build_context_aware_cache_key``, ``_is_standalone_question``
  * metadata builders used by ``ResultAssemblyStage``:
    ``_build_retrieval_meta``, ``_build_trigger_events``,
    ``_build_safety_events``, ``_build_spans``, ``_build_response_data``
  * the ``_stage`` telemetry helper (used by ``StageRunner``)

All spiritual-accuracy guarantees (guardrails, distress detection,
verification thresholds, doctrinal keyword injection) are preserved —
the stage bodies are verbatim moves, not rewrites.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import re
import time
import uuid
from typing import Any

from app.config import settings
from app.context import correlation_id_var, queue_timing_var
from app.dependencies import ServiceContainer
from app.log_safe import q_digest
from app.metrics import SEARCH_LATENCY_MS, observe_slo_latency
from app.orchestrator_utils import cache_language_key
from app.pipeline.result import PipelineResult
from app.pipeline.stages import PipelineContext, StageRunner, build_default_pipeline
from app.release_manifest import get_release_manifest
from app.routing_primitives import is_deterministic_greeting
from app.sanitization import pseudonymize_identity, sanitize_log_input
from app.turn_trace import TurnTrace, turn_note, turn_trace_var
from rag.memory import normalize_session_id
from services.health_monitor import HealthMonitor
from services.tenant_context import TenantContext
from services.turboquant_cache import TurboQuantCache, get_shared_vector_cache
from services.user_profile_service import _is_persistable_user_id

logger = logging.getLogger(__name__)


def _query_token(query: str) -> str:
    """Keyed 8-char token for log correlation: no dictionary reversal, never raw user content."""
    return q_digest(query)


def _resolve_effective_preferred_lang(user_msg: str, preferred_lang: str) -> str:
    """Fall back to the message's own script when the client declared no language.

    ``preferred_lang`` is ``chat_body.language or "en"`` (``app/api/chat.py``) --
    "en" whenever the caller omits the field, not only when it explicitly wants
    English. Every downstream language gate keys off this same string:
    ``is_indic``/``should_translate`` in ``prepare_request_state`` (translates
    the query to English *before* retrieval/CRAG grading) and every
    response-side gate (``TranslationStage``, ``CasualShortCircuitStage``,
    ``DoctrineCacheStage``, distress/guardrail translation). A caller that
    omits ``language`` but asks in Telugu/Kannada/etc. script therefore sent
    the UNTRANSLATED native-script text straight into retrieval and grading,
    and never got its answer translated back -- even though
    ``detect_message_lang`` already recognises the script from the text alone.
    Detect it once, here, so both directions inherit the fix. An explicit
    non-English ``preferred_lang`` is always respected as-is.
    """
    normalized = (preferred_lang or "en").lower().split("-", 1)[0]
    if normalized != "en":
        return preferred_lang
    from app.language_utils import detect_message_lang

    detected = detect_message_lang(user_msg)
    # "non_en" is a catch-all (CJK/Cyrillic/etc.) with no translation-service
    # language code -- only override with a real supported code.
    if detected in ("en", "non_en"):
        return preferred_lang
    return detected


def _personalize_scope_for(chat_body: Any, user: dict | None) -> str:
    """Cache scope for a personalize turn: clip identity + seeker identity.

    The ref digest alone is clip identity — two seekers personalizing the
    same clip would otherwise share personalized answers (cross-user leak).
    The user id enters only as a bounded SHA-256 digest, never raw. A
    failure returns the legacy key (fail-safe: eligibility still keeps
    personalize turns off the shared tiers).
    """
    try:
        from app.pipeline.stages.personalize_stage import (
            personalize_cache_scope,
            personalize_ref_from_request,
        )

        scope = personalize_cache_scope(personalize_ref_from_request(chat_body))
        if not scope:
            return ""
        uid = user.get("id", "anonymous") if user else "anonymous"
        user_fp = hashlib.sha256(str(uid).encode("utf-8")).hexdigest()[:12]
        return f"{scope}:u:{user_fp}"
    except Exception as exc:
        logger.debug("Personalize cache scope failed; using legacy key: %s", exc)
        return ""


def _assistant_corpus_conflicts(resolution: object, user: object) -> bool:
    """True when the assistant's corpus and an explicit user/TenantContext corpus differ."""
    from services.tenant_context import TenantContext, explicit_corpus_id_from_user

    scope = getattr(resolution, "scope", None)
    raw = getattr(scope, "corpus_id", None)
    assistant_corpus = raw.strip() if isinstance(raw, str) and raw.strip() else None
    if assistant_corpus is None:
        return False
    claims = {explicit_corpus_id_from_user(user if isinstance(user, dict) else None)}
    if TenantContext.is_corpus_explicit():
        claims.add(TenantContext.get_corpus().strip() or None)
    claims.discard(None)
    return any(claim != assistant_corpus for claim in claims)


class PipelineCoordinator:
    """Core pipeline shared between sync and streaming orchestrators."""

    def __init__(self, container: ServiceContainer) -> None:
        self.container = container
        self.coalescer = getattr(container, "coalescer", None)
        self._vector_cache: TurboQuantCache | None = None
        self._health_monitor: HealthMonitor | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def execute(self, **kwargs: Any) -> PipelineResult:
        """Run the stage chain, then emit exactly one ``answer_outcome``.

        Every terminal path (stage early return, exact/doctrine cache hit,
        timeout, crash) funnels through here, so the census is complete.
        Emission is failure-tolerant and carries no text or identity.
        """
        # Opt-in per-turn trace (LOG_TURN_TRACE_ENABLED). Created once, never replaced;
        # every hook only mutates it. With the flag off the var stays None, hooks no-op
        # and the record is byte-identical to before.
        trace_token = None
        if settings.log_turn_trace_enabled and turn_trace_var.get() is None:
            trace = TurnTrace()
            trace_token = turn_trace_var.set(trace)
            self._seed_turn_trace(trace, kwargs)
        try:
            result = await self._execute_stages(**kwargs)
            self._emit_answer_outcome(result, user_msg=kwargs.get("user_msg"))
            return result
        finally:
            if trace_token is not None:
                try:
                    turn_trace_var.reset(trace_token)
                except ValueError:  # reset from another context: leave it, logging only
                    pass

    @staticmethod
    def _note_queue_timing(timing: dict[str, Any], pipeline_start: float) -> None:
        """Queue wait, worker dispatch and ingress durations for the turn trace (ms)."""
        if turn_trace_var.get() is None:
            return
        try:
            admitted = float(timing.get("admitted_at") or 0.0)
            claimed = float(timing.get("claimed_at") or 0.0)
            fields: dict[str, Any] = {}
            if admitted and claimed:
                fields["queue_wait_ms"] = round(max(0.0, claimed - admitted) * 1000, 1)
            if claimed:
                fields["dispatch_ms"] = round(max(0.0, pipeline_start - claimed) * 1000, 1)
            if timing.get("ingress_ms") is not None:
                fields["ingress_ms"] = float(timing["ingress_ms"])
            turn_note(**fields)
        except (RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return

    @staticmethod
    def _seed_turn_trace(trace: TurnTrace, kwargs: dict[str, Any]) -> None:
        """Ids and sizes only: never the message itself."""
        try:
            msg = kwargs.get("user_msg")
            trace.note(
                "turn",
                q_len=len(msg) if isinstance(msg, str) else None,
                lang=str(kwargs.get("preferred_lang") or "")[:8],
                job_id=str(kwargs.get("job_id") or "")[:40],
                correlation_id=str(correlation_id_var.get() or "")[:40],
                pid=os.getpid(),
            )
        except (RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return

    @staticmethod
    def _emit_answer_outcome(result: PipelineResult, user_msg: Any = None) -> None:
        try:
            from app.answer_outcome import build_answer_outcome, emit_answer_outcome
            from app.grounding import grounding_state_for
            from services.cost_tracker import token_accumulator_var
            from services.fp_fail_closed import fail_closed_active

            trace = result.evaluation_trace if isinstance(result.evaluation_trace, dict) else {}
            acc = token_accumulator_var.get()
            llm_calls = list(acc.llm_calls) if acc is not None else []
            route_meta = result.route_metadata if isinstance(result.route_metadata, dict) else {}
            stage_timings = route_meta.get("stage_timings") or result.node_timings or {}

            emit_answer_outcome(
                build_answer_outcome(
                    trace=turn_trace_var.get(),
                    request_id=result.trace_id or None,
                    route_decision=result.route_decision,
                    route_reason=trace.get("routing_reason"),
                    grounding_state=grounding_state_for(result),
                    citations=result.citations,
                    verification=result.verification,
                    cache_hit=bool(result.cache_hit),
                    latency_ms=result.latency_ms,
                    model_used=result.model_used,
                    blocked=bool(result.blocked),
                    errored=result.route_decision in ("error", "timeout"),
                    stage_latencies_ms=stage_timings,
                    llm_calls=llm_calls,
                    # Keyed digest, never the message: lets replay match the question.
                    query_fingerprint=_query_token(user_msg) if isinstance(user_msg, str) else None,
                ),
                # NEW-SEC-1 (OPS-001): keyed to the posture (generated teaching
                # not allowed), not to the bridge flag. With the bridge switched
                # off the detector must still see generated teaching.
                first_person_only=fail_closed_active(),
            )
        except Exception as exc:  # never let telemetry break a response
            logger.debug("answer outcome not recorded: %s", type(exc).__name__)

    async def _execute_stages(
        self,
        *,
        user_msg: str,
        preferred_lang: str,
        chat_body: Any,
        meditation_step: int = 0,
        session_id: str | None = None,
        user: dict | None = None,
        is_benchmark: bool = False,
        stream_queue: Any | None = None,
        job_id: str | None = None,
        queue_timing: dict[str, float] | None = None,
    ) -> PipelineResult:
        """Execute the full stage pipeline and return a PipelineResult.

        Signature is identical to the pre-refactor version, so
        ``orchestrator.py`` and ``stream_orchestrator.py`` need no changes.
        """
        start_time = time.time()
        preferred_lang = _resolve_effective_preferred_lang(user_msg, preferred_lang)
        inherited_queue_timing = dict(queue_timing or queue_timing_var.get() or {})
        if inherited_queue_timing:
            inherited_queue_timing["pipeline_start_at"] = start_time
            self._note_queue_timing(inherited_queue_timing, start_time)
        chat_body_messages = (
            [m.model_dump() for m in chat_body.messages] if hasattr(chat_body, "messages") else []
        )
        assistant = getattr(chat_body, "assistant", None)
        assistant_slug = getattr(assistant, "slug", None)
        assistant_resolution = None
        if assistant_slug:
            from app.assistant_authorization import resolve_effective_assistant

            assistant_resolution = await resolve_effective_assistant(
                assistant_slug, user, self.container
            )
            if assistant_resolution is not None and _assistant_corpus_conflicts(
                assistant_resolution, user
            ):
                # Why: the assistant's corpus used to win silently over the user's corpus
                # claim, so retrieval ran on the assistant's corpus while the final evidence
                # check re-entered the user's corpus (PR #133 review P3). A conflicting
                # assistant is refused exactly like an unresolved one: no scope applied,
                # and the bridge refuses ``assistant_authorized=False``.
                logger.warning(
                    "Assistant %s refused: its corpus contradicts the user's corpus claim",
                    assistant_slug,
                )
                assistant_resolution = None
            if assistant_resolution is not None:
                assistant_slug = assistant_resolution.slug
                assistant_system_prompt = assistant_resolution.system_prompt
                assistant_knowledge_tags = list(assistant_resolution.knowledge_tags)
                if assistant is not None:
                    assistant.system_prompt = assistant_system_prompt
                    assistant.knowledge_tags = assistant_knowledge_tags
            else:
                assistant_system_prompt = None
                assistant_knowledge_tags = []
        else:
            assistant_system_prompt = None
            assistant_knowledge_tags = []
        assistant_config_present = bool(assistant_slug)
        response_preferences = getattr(chat_body, "response_preferences", None)
        response_preferences_data = (
            response_preferences.model_dump(mode="json")
            if hasattr(response_preferences, "model_dump")
            else {}
        )
        # T-B14: the personalize prompt text is identical for every clip, so
        # the ref identity scopes the key (bounded digest, never clip text).
        # Review 2026-10-14: the ref alone is clip identity, NOT user
        # identity — two seekers personalizing the same clip would share
        # personalized answers. Append a bounded digest of the user id so a
        # personalize turn is cached per (seeker, clip), never cross-user.
        personalize_scope = _personalize_scope_for(chat_body, user)
        cache_key = self._build_context_aware_cache_key(
            user_msg,
            preferred_lang,
            chat_body_messages,
            assistant_slug,
            assistant_system_prompt,
            assistant_knowledge_tags,
            response_preferences_data,
            personalize_scope=personalize_scope,
        )
        if assistant_resolution is not None:
            scope = assistant_resolution.scope
            scope_key = "|".join(
                [
                    scope.corpus_id,
                    scope.teacher_id or "",
                    scope.graph_namespace or "",
                    scope.source_release_id or "",
                    scope.rights_status,
                ]
            )
            cache_key = f"{cache_key}:scope={hashlib.sha256(scope_key.encode()).hexdigest()[:16]}"
        is_indic = bool(preferred_lang) and not preferred_lang.startswith("en")
        user_id = user.get("id", "anonymous") if user else "anonymous"
        stable_session_id = normalize_session_id(session_id, user_id)
        trace_id = str(uuid.uuid4())

        ctx = PipelineContext(
            container=self.container,
            coordinator=self,
            request=chat_body,
            user_msg=user_msg,
            preferred_lang=preferred_lang,
            meditation_step=meditation_step,
            session_id=session_id,
            user=user,
            is_benchmark=is_benchmark,
            stream_queue=stream_queue,
            trace_id=trace_id,
            start_time=start_time,
            job_id=job_id,
            queue_timing=inherited_queue_timing,
            cache_key=cache_key,
            query_for_embedding=user_msg,
            is_indic=is_indic,
            user_id=user_id,
            stable_session_id=stable_session_id,
            chat_body_messages=chat_body_messages,
            followup_hint_user_turn=getattr(chat_body, "_followup_hint_user_turn", None),
            assistant_config_present=assistant_config_present,
            assistant_scope=(
                assistant_resolution.scope if assistant_resolution is not None else None
            ),
            assistant_authorized=(not assistant_slug or assistant_resolution is not None),
            incognito=bool(getattr(chat_body, "incognito", False)),
            # `is True`, not bool(): the request contract types this as a real
            # pydantic bool, so anything else means "not set". A MagicMock in a
            # test auto-creates a truthy attribute for any name, which bool()
            # would read as an opt-in and silently disable the cache.
            cache_bypass=getattr(chat_body, "cache_bypass", False) is True,
        )

        # Pre-stage personalization probe: CacheCheckStage is stage #1 while
        # RequestStateStage (which builds state.memory_context via
        # prepare_user_memory) runs later in the chain, so ctx.state is empty at
        # cache-lookup time. The flag must be computed here, BEFORE the chain,
        # or the cache read guard would silently degrade to dead code again.
        confirmed: list[bool] = []
        skip_memory_probe = False
        if not ctx.incognito and not is_deterministic_greeting(user_msg):
            try:
                from app.pipeline.stages.off_topic_stage import should_skip_long_term_memory

                skip_memory_probe = should_skip_long_term_memory(user_msg)
            except Exception as exc:
                # A routing-helper failure must not weaken cache isolation.
                logger.debug("Fast memory relevance probe failed closed: %s", type(exc).__name__)
        ctx.personalization_eligible = (
            False
            if ctx.incognito or is_deterministic_greeting(user_msg) or skip_memory_probe
            else await self._compute_personalization_eligible(user_id, confirmed)
        )
        ctx.personal_context_confirmed = bool(confirmed) and not ctx.incognito
        # This flag decides whether a request may read the shared
        # (language, message) caches. When it is wrong, the symptom is a
        # generic cached answer served to someone with memories — and there was
        # no way to tell that from a legitimate cache hit.
        logger.info(
            "PERSONALIZATION_PROBE user=%s incognito=%s eligible=%s",
            pseudonymize_identity(str(user_id)),
            ctx.incognito,
            ctx.personalization_eligible,
        )

        try:
            result = await asyncio.wait_for(
                StageRunner.run(build_default_pipeline(), ctx, coordinator=self),
                # Keep a small drain allowance, but never add a full extra
                # minute beyond the configured pipeline budget. The previous
                # +60s caused client-side 120s timeouts before our graceful
                # fallback could be returned.
                timeout=settings.pipeline_timeout + 5,
            )
        except TimeoutError:
            logger.error(
                "Pipeline timed out for user %s: query_token='%s' trace='%s'",
                pseudonymize_identity(str(user_id)),
                _query_token(user_msg),
                sanitize_log_input(str(trace_id)),
            )
            latency_ms = int((time.time() - start_time) * 1000)
            return PipelineResult(
                final_answer="The Guru took too long to respond. Please try again.",
                intent="TIMEOUT",
                trace_id=trace_id,
                latency_ms=latency_ms,
                model_used=None,
                model_provider=None,
                route_decision="timeout",
                release_manifest=get_release_manifest().to_dict(),
            )
        except Exception:
            logger.exception(
                "Pipeline crashed for user %s: query_token='%s' trace='%s'",
                pseudonymize_identity(str(user_id)),
                _query_token(user_msg),
                sanitize_log_input(str(trace_id)),
            )
            latency_ms = int((time.time() - start_time) * 1000)
            return PipelineResult(
                final_answer="The Guru encountered an error. Please try again.",
                intent="ERROR",
                trace_id=trace_id,
                latency_ms=latency_ms,
                model_used=None,
                model_provider=None,
                route_decision="error",
                release_manifest=get_release_manifest().to_dict(),
            )

        if result is None:
            # ponytail: defensive — ResultAssemblyStage is terminal, but guard anyway
            latency_ms = int((time.time() - start_time) * 1000)
            return PipelineResult(
                final_answer="The Guru is unable to answer this question. Please try again.",
                intent="ERROR",
                trace_id=trace_id,
                latency_ms=latency_ms,
                model_used=None,  # error fallback — no model produced this text
                model_provider=None,
                route_decision="error",
                release_manifest=get_release_manifest().to_dict(),
            )

        if result.release_manifest is None:
            result = dataclasses.replace(result, release_manifest=get_release_manifest().to_dict())

        if not result.spans and getattr(ctx, "stage_telemetry", None):
            result = dataclasses.replace(
                result,
                spans=self._build_spans(
                    {},
                    ctx.stage_telemetry,
                    ctx.queue_timing,
                    result.route_metadata,
                ),
            )

        # Cache-hit results are built with latency_ms=0; apply the real elapsed time.
        if result.cache_hit:
            latency_ms = int((time.time() - start_time) * 1000)
            res = result.with_latency(latency_ms)
            # cache hits are inherently the fast path (pinned by
            # test_cache_hit_observes_slo_latency_once) — "standard" belongs
            # only to the real-graph-execution fallback below.
            observe_slo_latency(res.query_tier or "fast", latency_ms / 1000.0)
            return res

        observe_slo_latency(result.query_tier or "standard", time.time() - start_time)
        return result

    # ------------------------------------------------------------------
    # Pre-stage personalization probe (consumed by the cache stage guards)
    # ------------------------------------------------------------------

    async def _compute_personalization_eligible(
        self, user_id: str, confirmed: list[bool] | None = None
    ) -> bool:
        """Request-level personalization probe, run BEFORE the stage chain.

        CacheCheckStage is stage #1; RequestStateStage (which builds
        state.memory_context via prepare_user_memory) runs later, so ctx.state
        is empty at cache-lookup time. The cache guards therefore key off this
        flag. The signal mirrors prepare_user_memory's own guards: anonymous /
        non-persistable user ids never receive memory_context (early returns),
        while a persistable user is eligible when any memory source holds data.
        Conservative on error/timeout: a failed probe returns True so a
        personalized query can never be replayed from the shared cache.
        """
        if not _is_persistable_user_id(user_id):
            return False
        try:
            return await asyncio.wait_for(self._probe_has_memory(user_id, confirmed), timeout=0.200)
        except Exception as exc:
            # Conservative: a failed probe returns True so a personalized query
            # can never be replayed from the shared cache — but the swallowed
            # failure must stay visible in logs.
            logger.debug(
                "Personalization probe failed for user %s, returning conservative True: %s",
                pseudonymize_identity(str(user_id)),
                exc,
            )
            return True

    async def _probe_has_memory(self, user_id: str, confirmed: list[bool] | None = None) -> bool:
        """True if any probed memory source holds data for ``user_id``.

        user_profile.get_recent_memories and memory_service.get_core are the
        two side-effect-free, bounded probes. SecondBrainService.unlock() is
        deliberately NOT probed: it provisions a vault for vaultless users as a
        side effect, which a cache fast path must not trigger. A
        second-brain-only user is a theoretical residual gap (MemoryStage
        writes conversation memories alongside brain notes); the write guard's
        state-based fallback still covers that case.
        """
        profile_service = getattr(self.container, "user_profile", None)
        if profile_service is not None:
            try:
                if await profile_service.get_recent_memories(user_id, limit=1):
                    if confirmed is not None:
                        confirmed.append(True)
                    return True
            except Exception as exc:
                # A failed probe cannot prove absence: protect the shared-cache
                # isolation invariant rather than assuming this user is generic.
                logger.debug(
                    "user_profile.get_recent_memories probe failed for user %s, "
                    "treating as has-memory: %s",
                    pseudonymize_identity(str(user_id)),
                    exc,
                )
                return True

        # The remaining independent stores are only probed when the fast legacy
        # profile probe is empty. Query them concurrently so a user with no
        # profile/core memory does not pay two sequential database round trips
        # before the cache can answer. Errors are represented as None and remain
        # conservative: uncertainty must never enable a shared-cache response.
        async def probe_core_memory() -> bool | None:
            memory_service = getattr(self.container, "memory_service", None)
            if memory_service is None:
                return False
            try:
                return bool(await memory_service.get_core(user_id))
            except Exception as exc:
                logger.debug(
                    "memory_service.get_core probe failed for user %s, treating as has-memory: %s",
                    pseudonymize_identity(str(user_id)),
                    exc,
                )
                return None

        async def probe_canonical_memory() -> bool | None:
            if getattr(self.container, "canonical_memory_integration", None) is None:
                return False
            db = getattr(self.container, "supabase_client", None)
            if db is None:
                return False
            try:

                def _check_db():
                    resp = (
                        db.table("canonical_memories")
                        .select("id")
                        .eq("user_id", user_id)
                        .eq("status", "active")
                        .limit(1)
                        .execute()
                    )
                    data = getattr(resp, "data", None)
                    if isinstance(data, list) and len(data) > 0:
                        return True
                    # Check guru_memories (Second Brain reflections)
                    g_resp = (
                        db.table("guru_memories")
                        .select("id")
                        .eq("user_id", user_id)
                        .limit(1)
                        .execute()
                    )
                    g_data = getattr(g_resp, "data", None)
                    if isinstance(g_data, list) and len(g_data) > 0:
                        return True
                    # Check user_streaks (active sadhana journey)
                    s_resp = (
                        db.table("user_streaks")
                        .select("current_streak")
                        .eq("user_id", user_id)
                        .gt("current_streak", 0)
                        .limit(1)
                        .execute()
                    )
                    s_data = getattr(s_resp, "data", None)
                    if isinstance(s_data, list) and len(s_data) > 0:
                        return True
                    return False

                return await asyncio.to_thread(_check_db)
            except Exception as exc:
                logger.debug(
                    "canonical_memories probe failed for user %s, treating as has-memory: %s",
                    pseudonymize_identity(str(user_id)),
                    exc,
                )
                return None

        core_has_memory, canonical_has_memory = await asyncio.gather(
            probe_core_memory(), probe_canonical_memory()
        )
        if core_has_memory is True or canonical_has_memory is True:
            if confirmed is not None:
                confirmed.append(True)
            return True
        # A failed/timeout probe is not proof that the user has no memories.
        if core_has_memory is None or canonical_has_memory is None:
            return True
        return False

    # ------------------------------------------------------------------
    # Telemetry helper (used by StageRunner)
    # ------------------------------------------------------------------

    async def _stage(
        self,
        name: str,
        trace_id: str,
        *,
        start_ns: int = 0,
        status: str = "success",
        error_type: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        """No-op: the per-stage event-bus (events.py/publisher.py/sinks.py) was
        deleted as dead code -- every configured sink discarded the event, so
        this call did nothing on every request. Kept as a no-op because
        StageRunner calls it unconditionally after every stage."""
        return None

    # ------------------------------------------------------------------
    # Private helpers (called by stages via ctx.coordinator)
    # ------------------------------------------------------------------

    def _ensure_vector_cache(self) -> TurboQuantCache:
        """Bind the process-wide vector cache (this coordinator is rebuilt per request)."""
        if self._vector_cache is None:
            self._vector_cache = get_shared_vector_cache()
        return self._vector_cache

    async def _check_vector_cache(
        self, cache_key: str, query_text: str, threshold: float | None = None
    ) -> tuple[str, list, str] | None:
        """Check vector cache. Returns (response, citations, intent) or None."""
        vcache = self._ensure_vector_cache()
        if vcache is None or vcache.size == 0:
            return None

        embedding = await self._embed_query(query_text)
        if embedding is None:
            return None

        target_threshold = (
            threshold if threshold is not None else settings.semantic_cache_similarity
        )
        results = vcache.search(
            query_embedding=embedding,
            top_k=1,
            threshold=target_threshold,
        )
        if not results:
            return None

        best = results[0]
        meta = best["metadata"]
        score = best["score"]
        SEARCH_LATENCY_MS.labels(path="p90").observe(float(score))
        return (
            meta.get("response", ""),
            meta.get("citations", []),
            meta.get("intent", "QUERY"),
        )

    def _build_context_aware_cache_key(
        self,
        user_msg: str,
        preferred_lang: str,
        chat_history: list[dict] | None = None,
        assistant_slug: str | None = None,
        assistant_system_prompt: str | None = None,
        assistant_knowledge_tags: list[str] | None = None,
        response_preferences: dict | None = None,
        personalize_scope: str = "",
    ) -> str:
        """Build cache key that handles follow-up questions.

        The key is prefixed with the active tenant so answers never bleed
        across tenants: the hot/exact/semantic/vector caches are all
        process- or Redis-wide, and without a tenant scope one tenant's
        generic answer would be served to every other tenant. TenantContext
        defaults to "default" (legacy single-tenant) for anonymous requests.

        A custom assistant persona changes the answer to the same question, so
        its configuration is part of the key. There is no server-side persona
        registry to validate a client-supplied ``assistant`` against, so the
        cache stages bypass the shared tiers entirely for such requests (see
        ``assistant_config_present`` on PipelineContext). The key still carries
        a bounded SHA-256 fingerprint of the effective assistant configuration
        (slug + system_prompt + knowledge_tags — never the raw prompt text) so
        any non-guarded cache use can never reuse results across different
        effective configurations. Absent assistant config keeps the legacy key
        unchanged.
        """
        tenant = TenantContext.get() or "default"
        manifest = get_release_manifest()
        persona = ""
        if assistant_slug or assistant_system_prompt or assistant_knowledge_tags:
            config_text = "|".join(
                [
                    assistant_slug or "",
                    assistant_system_prompt or "",
                    ",".join(sorted(assistant_knowledge_tags or [])),
                ]
            )
            config_fp = hashlib.sha256(config_text.encode("utf-8")).hexdigest()[:16]
            persona = f":asst:{config_fp}"
        preference_scope = ""
        if response_preferences:
            preference_fp = hashlib.sha256(
                json.dumps(response_preferences, sort_keys=True).encode("utf-8")
            ).hexdigest()[:12]
            preference_scope = f":pref:{preference_fp}"
        # T-B14: the personalize prompt text is identical for every clip, so a
        # personalize turn carries its ref scope (bounded digest computed by
        # personalize_cache_scope — never clip text). Absent turns keep the
        # legacy key unchanged.
        personalize_scope = personalize_scope or ""
        collection = (
            getattr(settings, "first_person_collection", "")
            or getattr(settings, "qdrant_collection", "")
            or getattr(manifest, "corpus_version", "")
            or "v10"
        )
        prompt_version = getattr(settings, "prompt_version", "v1")
        cache_version = getattr(settings, "cache_key_version", "v2")
        ontology_version = getattr(settings, "ontology_version", "v1")
        version_scope_str = (
            f":rel:{manifest.release_id}:pol:{manifest.policy_version}"
            f":col:{collection}:ont:{ontology_version}:pv:{prompt_version}:cv:{cache_version}"
        )
        if (
            ":" in manifest.release_id
            or ":" in manifest.policy_version
            or ":" in collection
            or ":" in ontology_version
            or ":" in prompt_version
            or ":" in cache_version
        ):
            scope_digest = hashlib.sha256(version_scope_str.encode()).hexdigest()[:16]
            release_scope = f":rel:{scope_digest}"
        else:
            release_scope = version_scope_str
        base_key = f"tenant:{tenant}{release_scope}{persona}{preference_scope}{personalize_scope}:{cache_language_key(user_msg, preferred_lang)}"

        is_standalone = self._is_standalone_question(user_msg)
        if is_standalone:
            return base_key

        if chat_history:
            last_user_msg = None
            for msg in reversed(chat_history):
                if msg.get("role") == "user" and msg.get("content") != user_msg:
                    last_user_msg = msg.get("content", "")
                    break
            if last_user_msg:
                prev_hash = hashlib.md5(last_user_msg.encode(), usedforsecurity=False).hexdigest()[
                    :8
                ]
                return f"{base_key}:ctx:{prev_hash}"

        return base_key

    def _is_standalone_question(self, question: str) -> bool:
        """Detect if a question can be answered without context."""
        follow_up_patterns = [
            r"^(tell me )?more( about it)?",
            r"^(can you )?(elaborate|explain)( more| further)?",
            r"^(what )?(about|do you mean)",
            r"^(why|how) (is that|so)\?",
            r"^(go on|continue|and then|what else)",
            r"^(can you )?(give|provide) (an )?example",
            r"^(that )?(sounds|seems) (good|interesting|helpful)",
            r"^(yes|yeah|sure|ok|okay)(,? (please|go ahead))?",
            r"^(what|how) (about|does) (that|it) (work|mean)",
        ]
        question_lower = question.lower().strip()
        for pattern in follow_up_patterns:
            if re.match(pattern, question_lower):
                return False
        return True

    async def _embed_query(self, query_text: str) -> list[float] | None:
        """Compute embedding for a query text."""
        try:
            embedder = getattr(self.container, "embedding", None)
            if embedder is None:
                return None
            if hasattr(embedder, "encode_single_full"):
                enc = await asyncio.to_thread(embedder.encode_single_full, query_text)
                emb = enc.get("dense")
                if hasattr(emb, "tolist"):
                    return emb.tolist()
                return emb
            elif hasattr(embedder, "encode"):
                result = await asyncio.to_thread(embedder.encode, query_text)
                if isinstance(result, dict):
                    return result.get("dense") or result.get("embedding")
                if hasattr(result, "tolist"):
                    return result.tolist()
                return result
            return None
        except Exception:
            logger.warning("Failed to compute query embedding for vector cache", exc_info=True)
            return None

    def _is_circuit_open(self) -> bool:
        """Check if the circuit breaker is open for the active provider.

        P1-BE-4: uses the public ``LLMProvider.is_circuit_open()`` probe
        (services/llm/base.py) instead of traversing provider internals like
        ``_service._circuit``, which breaks silently on refactors. Providers
        without a circuit report False (never open) by default.
        """
        from app.container import get_llm_provider

        provider = get_llm_provider(self.container)
        if not hasattr(provider, "is_circuit_open"):
            # Unknown/legacy provider shape — treat as not open (fail-open,
            # same behavior as a provider without a breaker).
            return False
        try:
            result = provider.is_circuit_open()
            # Strict literal-bool test: real providers return plain bools.
            # Mock doubles (AsyncMock auto-attributes) return non-bool truthy
            # objects that must never trip the breaker.
            return result is True
        except Exception as e:
            # A throwing probe must not take the pipeline down — degrade to
            # not-open and surface the state loss in logs.
            logger.warning(f"is_circuit_open() probe failed, treating circuit as closed: {e}")
            return False

    def _circuit_open_result(
        self, is_benchmark: bool, start_time: float, trace_id: str | None = None
    ) -> PipelineResult:
        """Return an error PipelineResult when the circuit is open."""
        # No model ran: the request was refused before the graph. Reporting a
        # configured model name here (it used to be sarvam_cloud_model even on
        # openrouter) made traces claim an LLM answered.
        model = None
        msg = "The Guru is unable to answer this question. Please try again."
        latency_ms = int((time.time() - start_time) * 1000)
        return PipelineResult(
            final_answer=msg,
            intent="ERROR",
            trace_id=trace_id or str(uuid.uuid4()),
            latency_ms=latency_ms,
            model_used=model,
            model_provider=getattr(settings, "llm_provider", None),
            route_decision="error",
            # A provider circuit outage is a system error, not a user-safety
            # violation. Keep `blocked` false so the public grounding state is
            # not incorrectly rendered as `safety_redirect`.
            blocked=False,
            block_reason=None,
            release_manifest=get_release_manifest().to_dict(),
        )

    # ------------------------------------------------------------------
    # Metadata builders (called by ResultAssemblyStage)
    # ------------------------------------------------------------------

    @staticmethod
    def _build_retrieval_meta(citations: list) -> dict | None:
        if not citations:
            return None
        return {
            "chunk_ids": [c.get("id") if isinstance(c, dict) else "" for c in citations],
            "source_docs": [c.get("source_url") if isinstance(c, dict) else c for c in citations],
            "scores": [c.get("score", 0.0) if isinstance(c, dict) else 1.0 for c in citations],
            "top_k": len(citations),
            "hit": len(citations) > 0,
            # TrustNLP 2026 F21/F33: per-citation lane (qdrant/okf/
            # neo4j_subgraph/lightrag), so a caller can tell which knowledge
            # source produced a given citation instead of grepping logs.
            # Deliberately reads "knowledge_source", not "content_type" --
            # the latter is Qdrant's own payload field (video_enhanced/
            # summary/contextual) and already means something else.
            "lanes": [
                c.get("knowledge_source", "qdrant") if isinstance(c, dict) else "qdrant"
                for c in citations
            ],
        }

    @staticmethod
    def _build_trigger_events(assessment: Any) -> list[dict]:
        if assessment and getattr(assessment, "level", None) and assessment.level.value >= 2:
            return [
                {
                    "name": "DISTRESS",
                    "metadata": {
                        "level": assessment.level.name,
                        "confidence": assessment.confidence,
                        "signals": assessment.detected_signals,
                    },
                }
            ]
        return []

    @staticmethod
    def _build_safety_events(input_check: dict, output_check: dict) -> list[dict]:
        events = []
        if input_check.get("blocked"):
            events.append(
                {
                    "event_type": "INPUT_GUARDRAIL",
                    "decision": "BLOCKED",
                    "reason": input_check.get("reason") or "Harmful input detected",
                }
            )
        if output_check.get("blocked"):
            events.append(
                {
                    "event_type": "OUTPUT_GUARDRAIL",
                    "decision": "BLOCKED",
                    "reason": output_check.get("reason") or "Harmful output detected",
                }
            )
        return events

    @staticmethod
    def _build_spans(
        result: dict,
        stage_telemetry: list[dict[str, Any]] | None = None,
        queue_timing: dict[str, float] | None = None,
        route_metadata: dict[str, Any] | None = None,
    ) -> list[dict]:
        """Build a bounded, privacy-safe timing projection.

        ``metrics`` remains supported for node-level timings. StageRunner records
        relative stage boundaries separately, exposing queue/preparation/assembly
        gaps without exporting prompts, memory, answers, or arbitrary graph
        metadata to response consumers or telemetry dashboards.
        """
        spans: list[dict] = []
        metrics = result.get("metrics") or {}
        for name, duration in metrics.items():
            try:
                duration_ms = max(0, int(float(duration) * 1000))
            except (TypeError, ValueError):
                continue
            spans.append({"span_name": str(name)[:64], "start_ms": 0, "duration_ms": duration_ms})

        for record in stage_telemetry or []:
            if not isinstance(record, dict):
                continue
            stage = str(record.get("stage") or "unknown")[:64]
            try:
                start_ms = max(0.0, float(record.get("start_ms") or 0.0))
                duration_ms = max(0.0, float(record.get("duration_ms") or 0.0))
            except (TypeError, ValueError):
                continue
            span = {
                "span_name": f"pipeline.{stage}",
                "start_ms": round(start_ms, 2),
                "duration_ms": round(duration_ms, 2),
                "status": str(record.get("status") or "success")[:32],
            }
            error_code = record.get("error_code")
            if error_code:
                span["error_code"] = str(error_code)[:64]
            release_id = record.get("release_id")
            if release_id:
                span["release_id"] = str(release_id)[:128]
            spans.append(span)

        route = route_metadata or {}
        safe_route = {
            key: str(route[key])[:128]
            for key in (
                "requested_variant",
                "selected_variant",
                "detected_cache_tier",
                "normalized_query_tier",
                "on_device_intent",
                "decision_method",
                "policy_version",
            )
            if route.get(key) is not None
        }
        if safe_route:
            spans.append(
                {
                    "span_name": "route.decision",
                    "start_ms": 0,
                    "duration_ms": 0,
                    "attributes": safe_route,
                }
            )

        # Queue spans are relative to queue admission, while pipeline stages are
        # relative to pipeline start. Keeping the names explicit avoids implying
        # a single clock origin and lets offline analysis sum the correct budget.
        timing = queue_timing or {}
        try:
            admitted = float(timing.get("admitted_at"))
            claimed = float(timing.get("claimed_at"))
            dispatch = float(timing.get("dispatch_started_at"))
            pipeline_start = float(timing.get("pipeline_start_at"))
        except (TypeError, ValueError):
            admitted = claimed = dispatch = pipeline_start = 0.0
        if admitted and claimed:
            spans.append(
                {
                    "span_name": "queue.admission_wait",
                    "start_ms": 0,
                    "duration_ms": round(max(0.0, (claimed - admitted) * 1000), 2),
                }
            )
        if claimed and dispatch:
            spans.append(
                {
                    "span_name": "queue.worker_dispatch",
                    "start_ms": 0,
                    "duration_ms": round(max(0.0, (dispatch - claimed) * 1000), 2),
                }
            )
        if admitted and pipeline_start:
            spans.append(
                {
                    "span_name": "queue.to_pipeline_start",
                    "start_ms": 0,
                    "duration_ms": round(max(0.0, (pipeline_start - admitted) * 1000), 2),
                }
            )
        return spans

    @staticmethod
    def _build_response_data(result: dict, intent: str) -> dict:
        is_rag = intent == "QUERY"

        confidence = result.get("confidence_score")
        if confidence is None or (is_rag and confidence == 7.0):
            from services.confidence_scorer import calculate_confidence

            conf_state = {
                "faithfulness_score": result.get("faithfulness_score", 1.0 if not is_rag else None),
                "verification": result.get("verification")
                or {
                    "passed": result.get("is_faithful", True),
                    "cove_pass_ratio": 1.0 if result.get("is_faithful", True) else 0.0,
                },
                "reranked_docs": result.get("reranked_docs") or result.get("documents") or [],
                "citations": result.get("citations") or [],
                "evaluation_trace": result.get("evaluation_trace") or {},
            }
            confidence = calculate_confidence(conf_state)

        # A retrieval failure (no_context) is not a faithful answer and not a
        # hallucination — there was nothing to be faithful to. Emit NULL so it
        # is excluded from the faithfulness percentile instead of recorded as
        # 1.0, which had a retrieval outage reading as a perfect answer.
        no_context = is_rag and bool(result.get("no_context"))
        verification = result.get("verification") or {}
        partial_evidence = (
            verification.get("method") == "grounded_partial_evidence"
            and verification.get("partial") is True
            and bool(result.get("citations"))
        )
        return {
            # `.get("faithfulness_score")` (no fabricated 0.0 default): a key
            # genuinely ABSENT from the graph result means verification never
            # ran, which must read as "not computed" (None), never as a real
            # measured 0.0 failure -- 39/88 run-1 rows with faithfulness=0.0
            # were grounded and non-hallucinated (defect 3). A route that
            # explicitly sets faithfulness_score=0.0 (a real computed failure)
            # is unaffected: the key is present, so `.get()` returns it as-is.
            "faithfulness": None
            if no_context
            else (result.get("faithfulness_score") if is_rag else 1.0),
            # A partial-evidence response is deterministic text copied from
            # retrieved, citable documents. The rejected model draft may have
            # is_faithful=False, but that must not turn the excerpt envelope
            # into a public hallucination signal.
            "hallucination_flag": False
            if partial_evidence
            else (
                not result.get("is_faithful")
                if (is_rag and result.get("is_faithful") is not None)
                else False
            ),
            "judge_reasoning": result.get("verification_reason", "") if is_rag else "",
            "confidence_score": confidence,
            "node_timings": result.get("node_timings", {}),
        }
