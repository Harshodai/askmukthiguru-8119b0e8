"""Cache stages — exact/semantic/vector cache lookup and post-graph cache update.

Bodies extracted verbatim from PipelineCoordinator._check_cache /
_update_cache / _check_vector_cache. Helpers (_check_vector_cache,
_ensure_vector_cache, _embed_query) stay on the coordinator and are
reached via ``ctx.coordinator``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.config import settings
from app.constants import is_graceful_degradation
from app.metrics import CACHE_OPERATIONS, REQUEST_COUNT, SEARCH_PATH_TOTAL
from app.pipeline.result import PipelineResult
from app.pipeline.stages.base import Stage
from app.pipeline.stages.distress_stage import has_crisis_keywords
from app.release_manifest import get_release_manifest
from app.route_taxonomy import RoutingProvenance, record_routing_decision
from app.routing_primitives import is_deterministic_greeting
from services.cache.version_scope import release_version_scope
from services.chat_evidence import citations_current, response_evidence_current
from services.hot_cache import hot_cache
from services.seeker.consent import requires_current_learning_state

if TYPE_CHECKING:
    from app.pipeline.stages.context import PipelineContext

logger = logging.getLogger(__name__)


def _recent_user_history_has_distress(ctx: PipelineContext, limit: int = 8) -> bool:
    """Skip shared caches when recent user turns contain distress signals.

    A neutral follow-up ("what about that?") can be dangerous to cache if the
    prior turn contains suicidal ideation. Keep this a cheap regex-only check;
    the full DistressStage still performs the actual graduated assessment.
    """
    history = getattr(ctx, "chat_body_messages", None) or []
    try:
        from app.pipeline.stages.distress_stage import has_crisis_keywords

        for message in history[-limit:]:
            role = (
                message.get("role", "")
                if isinstance(message, dict)
                else getattr(message, "role", "")
            )
            content = (
                message.get("content", "")
                if isinstance(message, dict)
                else getattr(message, "content", "")
            )
            if role in ("user", "human") and content and has_crisis_keywords(str(content)):
                return True
    except Exception as exc:
        # This is a privacy/safety bypass, not a best-effort relevance hint.
        # If history cannot be screened, disable cache reads for this turn.
        logger.warning(
            "Recent-history cache safety screen failed; bypassing caches: %s", type(exc).__name__
        )
        return True
    return False


def _is_personalization_eligible(ctx: PipelineContext) -> bool:
    """Single source of truth for the personalization-eligibility predicate.

    A query is personalization-eligible when the request carries this user's
    ``memory_context`` (core facts + recent turns). The shared caches key on
    (language, message) only, so an eligible query must never read from or
    write to them. Used by both CacheCheckStage (read guard) and
    CacheUpdateStage (write guard) so the two sides can never drift.

    Primary signal is the request-level ``personalization_eligible`` flag on
    the PipelineContext, populated by PipelineCoordinator.execute() BEFORE the
    stage chain (CacheCheckStage runs before RequestStateStage, so
    ``state.memory_context`` is empty at lookup time). The state-based check is
    kept as a fallback so direct-stage callers (unit tests) and the write
    guard's later-in-chain view agree with the same source of truth.
    """
    attachment_context = getattr(ctx.request, "attachment_context", None)
    # A non-default guru_tone changes the generated answer, so it must bypass
    # the shared caches for the same reason memory_context does: a direct/poetic
    # answer must never be replayed to a user who asked with the default voice.
    guru_tone = getattr(ctx.request, "guru_tone", None)
    return bool(
        ctx.personalization_eligible
        or (ctx.state and ctx.state.get("memory_context"))
        or (isinstance(attachment_context, str) and attachment_context)
        or guru_tone in ("direct", "poetic")
    )


def _cache_route_metadata(ctx: PipelineContext, cache_class: str) -> dict[str, str]:
    """Return bounded, internal-only route facts for a cache-served response."""
    metadata = dict(getattr(ctx, "route_metadata", {}) or {})
    metadata.update(
        {
            "requested_variant": str(getattr(ctx, "detected_query_tier", None) or "unknown")[:32],
            "selected_variant": cache_class[:32],
            "detected_cache_tier": str(getattr(ctx, "detected_query_tier", None) or "unknown")[:32],
            "normalized_query_tier": str(getattr(ctx, "preclassified_tier", None) or "unknown")[
                :32
            ],
            "on_device_intent": str(getattr(ctx, "preclassified_intent", None) or "unknown")[:32],
            "decision_method": "cache_hit",
            "policy_version": str(
                get_release_manifest().to_dict().get("policy_version", "unknown")
            )[:128],
        }
    )
    return metadata


def _is_assistant_config_present(ctx: PipelineContext) -> bool:
    """Single source of truth for the assistant-configuration bypass predicate.

    True when the request carries client-supplied assistant configuration
    (slug / system_prompt / knowledge_tags). There is no server-side persona
    registry to validate it against, so the shared caches must neither read
    nor write for these requests: a stale answer generated under one
    effective configuration must never be replayed for a different one.
    Populated by PipelineCoordinator.execute() BEFORE the stage chain, same
    as ``personalization_eligible``.
    """
    return bool(ctx.assistant_config_present)


def _cache_scope_from_ctx(ctx: PipelineContext) -> tuple[str | None, str | None]:
    """Extract trusted ``(tenant_id, corpus_id)`` from request context for cache validation."""
    from services.tenant_context import TenantContext

    user = getattr(ctx, "user", None)
    user_dict = user if isinstance(user, dict) else {}
    app_meta = user_dict.get("app_metadata")
    meta_dict = app_meta if isinstance(app_meta, dict) else {}

    tenant_id = (
        TenantContext.get().strip().lower()
        if TenantContext.is_explicit()
        else (
            str(user_dict.get("tenant_id") or meta_dict.get("tenant_id") or "").strip().lower()
            or None
        )
    )
    corpus_id: str | None = None
    assistant_scope = getattr(ctx, "assistant_scope", None)
    # Only an explicitly authorized assistant scope applies; a missing flag is not consent.
    if assistant_scope is not None and getattr(ctx, "assistant_authorized", False) is True:
        raw_scope_corpus = getattr(assistant_scope, "corpus_id", None)
        if isinstance(raw_scope_corpus, str) and raw_scope_corpus.strip():
            corpus_id = raw_scope_corpus.strip()
    if corpus_id is None and TenantContext.is_corpus_explicit():
        corpus_id = TenantContext.get_corpus().strip() or None
    if corpus_id is None:
        raw_user_corpus = user_dict.get("corpus_id") or meta_dict.get("corpus_id")
        if isinstance(raw_user_corpus, str) and raw_user_corpus.strip():
            corpus_id = raw_user_corpus.strip()
    return tenant_id, corpus_id


async def _invalidate_shared_entries(container, cache_key: str, *, semantic_query=None) -> None:
    """Purge previously-cached SHARED entries for one exact request scope.

    ``semantic_query`` is accepted separately because the exact cache key is
    release/tenant scoped while the semantic adapter's point ID is derived
    from its language-prefixed natural-language query. Both invalidations are
    targeted; this helper never clears a namespace or the whole cache.

    Called when a response was personalization-sensitive (write guard's
    skipped path): a stale entry written earlier by a non-personalized answer
    would otherwise keep shadowing personalization — the next seeker with
    memory would be served it straight from the shared cache. Delete every
    tier that exposes a per-key API: hot (exact-key invalidate) and semantic
    (per-query invalidate). The Redis exact tier and the vector tier expose no
    per-key delete from this module (only nuclear ``invalidate_all`` /
    ``clear``), so they are intentionally skipped rather than nuked. The
    residual window is bounded and harmless: Redis exact expires in
    ``_CACHE_TTL`` (3600 s), the vector tier is process-local and
    size-bounded (``faiss_cache_size`` eviction, no TTL) — and the read guard
    sits above every shared tier, so an eligible query never reads either
    one; only non-eligible readers can see the stale generic entry, for whom
    it is the correct answer.
    """
    try:
        hot_cache.invalidate(cache_key)
    except Exception as e:
        logger.debug("[cache stage] hot-cache invalidation failed: %s", e)

    semantic = getattr(container, "semantic_cache", None)
    if semantic is not None and getattr(semantic, "is_available", False):
        invalidate = getattr(semantic, "invalidate_by_query", None)
        if callable(invalidate):
            try:
                # The semantic adapter derives its point ID from the exact
                # natural-language query used at put time, not cache_key.
                await asyncio.to_thread(invalidate, semantic_query or cache_key)
            except Exception as e:
                logger.debug("[cache stage] semantic-cache invalidation failed: %s", e)


class CacheCheckStage(Stage):
    """Cache lookup across hot / vector / exact / semantic tiers.

    Short-circuits the pipeline with a PipelineResult on hit, returns None on miss.
    """

    name = "cache_check"

    async def run(self, ctx: PipelineContext) -> PipelineResult | None:
        if getattr(settings, "first_person_canonical_adapter_enabled", False) is True:
            ctx.route_metadata["cache_policy"] = "canonical_adapter_bypass"
            return None
        if getattr(settings, "latency_benchmark_cache_disabled", False):
            ctx.route_metadata["cache_policy"] = "disabled"
            logger.debug("Cache reads disabled for local latency benchmark")
            return None
        if ctx.cache_bypass:
            ctx.route_metadata["cache_policy"] = "bypass"
            logger.debug("Cache read skipped: per-request cache_bypass")
            return None
        if requires_current_learning_state(ctx.user_id):
            # Feedback is loaded later at the first-person bridge. Shared answers
            # cannot account for this user's request for a different passage.
            return None
        if ctx.incognito:
            logger.debug("Cache read skipped for incognito request")
            return None
        # Crisis-keyword bypass: DistressStage runs AFTER this stage in the
        # pipeline (kill_switch -> cache_check -> ... -> distress), so a cache
        # hit here would preempt crisis detection entirely. A cached benign
        # answer that happens to sit within semantic-cache similarity of a
        # crisis-adjacent message must never be served instead of routing to
        # DistressStage. Same cheap (<1ms) regex pre-screen chat.py already
        # uses for its own pre-pipeline admission gate (has_crisis_keywords).
        if has_crisis_keywords(ctx.user_msg or ""):
            logger.debug("Cache read skipped: current-turn distress pre-screen matched")
            return None
        if _recent_user_history_has_distress(ctx):
            logger.debug("Cache read skipped: recent user history contains distress signals")
            return None
        cache_key = ctx.cache_key
        query_text = ctx.query_for_embedding

        # Pure/vocative greetings are a deterministic observation, not a public
        # response shortcut at this stage. Guardrails still run later in order.
        # Seeding the request-scoped classification avoids a duplicate provider
        # classifier and lets the existing casual short-circuit decide safely.
        # This MUST run before the domain hint below: "Namaste Guruji" is not a
        # spiritual-domain query, so the generic skip masked the greeting
        # observation for every direct caller of this stage.
        if is_deterministic_greeting(query_text):
            ctx.preclassified_intent = "CASUAL"
            ctx.preclassified_tier = "tier2_simple"
            ctx.preclassified_reason = "deterministic_greeting"
            ctx.detected_query_tier = "tier2_simple"
            # Greetings are never valid shared-cache answers (the hot-cache
            # path already rejects CASUAL/GREETING entries). Skip all cache
            # probes and continue through the ordinary guardrail and greeting
            # stages, preserving the safety order and public contract.
            return None

        # Shared answer caches have no user/thread identity. If a query is not
        # recognizably in the spiritual-teaching domain, skip them rather than
        # replay a topic-adjacent teacher answer for a general task. This cheap
        # domain hint is not a safety classifier; DistressStage still runs later.
        try:
            from app.pipeline.stages.off_topic_stage import is_spiritual_domain_query

            if not is_spiritual_domain_query(ctx.user_msg or ""):
                logger.debug("Cache read skipped: general-knowledge query")
                return None
        except Exception as exc:
            # Fail safely: uncertain route means do not trust a shared cache.
            logger.debug("[cache stage] domain classifier unavailable: %s", type(exc).__name__)
            return None
        semantic_query = f"{ctx.preferred_lang or 'en'}:{query_text or ctx.user_msg}".strip()
        is_indic = ctx.is_indic
        preferred_lang = ctx.preferred_lang
        container = ctx.container

        # Read-side guard (mirror of CacheUpdateStage's write guard below): a query
        # personalized with this user's memory_context must never be served a generic
        # cached answer. The shared caches key on (language, message) only, so without
        # this guard a memory-context query could replay another seeker's generic answer.
        # The eligibility flag is populated by PipelineCoordinator.execute() BEFORE the
        # stage chain: CacheCheckStage runs ahead of RequestStateStage, so
        # state.memory_context would otherwise still be empty here — this guard was
        # dead code at lookup time and a personalized query could be served a generic
        # shared-cache answer written by another user. The predicate's state fallback
        # keeps direct-stage callers and the write guard consistent with the same flag.
        # INVARIANT: the eligibility guard MUST run before any shared-cache read; never
        # return a shared entry for a personalization-eligible query. It sits above every
        # lookup tier below (hot / vector / exact / semantic) on purpose — moving it
        # below any of them would reintroduce the cross-user replay.

        # Read-side guard for client-supplied assistant configuration: without a
        # server-side persona registry the effective system prompt / retrieval
        # scope cannot be validated, so a shared-cache entry written under one
        # configuration must never be replayed for another. Sits above every
        # lookup tier below (hot / vector / exact / semantic) on purpose.
        if _is_assistant_config_present(ctx):
            logger.debug("cache hit skipped: client-supplied assistant configuration present")
            return None

        # Out-of-corpus logistics queries must bypass the cache entirely. "upcoming programs
        # from Ekam" and "what is Ekam" embed close, so the semantic cache would otherwise
        # serve a teaching answer for a logistics question (and vice-versa). Skipping the
        # cache forces the query to intent_router's deterministic honest short-circuit
        # (intent.py:_is_logistics_query → LIVE_LOGISTICS).
        try:
            from rag.nodes.intent import _is_logistics_query

            if query_text and _is_logistics_query(query_text):
                logger.info(
                    "CacheCheck: logistics query — bypassing cache for the honest short-circuit."
                )
                return None
        except Exception as _e:
            logger.debug("[cache stage] suppressed non-critical error: %s", _e)

        # --- 1. Hot cache (sub-millisecond) ---
        # Personalized queries must never read from the shared hot cache — it has
        # no user scoping. Skip directly to user-scoped exact cache (step 3).
        scope_tenant, scope_corpus = _cache_scope_from_ctx(ctx)
        if not _is_personalization_eligible(ctx):
            hot_hit = hot_cache.get(cache_key)
            if hot_hit is not None:
                response, citations, cached_intent = hot_hit
                if not await citations_current(
                    citations, tenant_id=scope_tenant, corpus_id=scope_corpus
                ):
                    return None
                if cached_intent.upper() in ("CASUAL", "GREETING"):
                    return None
                CACHE_OPERATIONS.labels(cache_type="hot", result="hit").inc()
                record_routing_decision(
                    ctx,
                    RoutingProvenance(
                        layer="CACHE_CHECK",
                        decision="hot_cache",
                        method="hot_cache_hit",
                        confidence=1.0,
                        reason="In-memory hot cache hit",
                    ),
                )
                route_metadata = _cache_route_metadata(ctx, "hot_cache")
                route_metadata["routing_chain"] = list(getattr(ctx, "routing_chain", []))
                result = PipelineResult(
                    final_answer=response,
                    intent=cached_intent,
                    meditation_step=0,
                    citations=citations,
                    trace_id=ctx.trace_id,
                    latency_ms=0,
                    model_used=None,  # cached response — no model ran this request
                    model_provider=None,
                    route_decision="hot_cache",
                    cache_hit=True,
                    route_metadata=route_metadata,
                    release_manifest=get_release_manifest().to_dict(),
                )
                ctx.last_stage_status = "cached"
                return result

        # Determine query tier and dynamic cache threshold once, AFTER the hot
        # probe: hot/exact lookups use no threshold, so a hot hit must not pay
        # classifier/router latency. Reuse the existing on-device classifier
        # before semantic routing: this keeps obvious fast/casual requests off
        # the embedding/LLM selector and lets GraphStage consume the same
        # decision rather than classifying again.
        query_tier = "standard"
        if container and ctx.preclassified_reason != "deterministic_greeting":
            try:
                from app.orchestrator_utils import select_graph_for_query
                from rag.nodes.on_device_intent import classify_with_reason

                on_device_result = await asyncio.to_thread(classify_with_reason, query_text)
                if on_device_result:
                    ctx.preclassified_intent = str(on_device_result[0])[:32]
                    ctx.preclassified_tier = str(on_device_result[1])[:32]
                    ctx.preclassified_reason = str(on_device_result[2])[:64]
                # The classifier's intent is reusable, but its coarse tier is
                # not authoritative for complexity. Let the existing selector
                # combine intent with query-shape, deep-cue, and policy signals.
                query_tier = await select_graph_for_query(
                    query_text,
                    container=container,
                    detected_intent=ctx.preclassified_intent,
                )
                ctx.detected_query_tier = query_tier  # cache for GraphStage
            except Exception as e:
                logger.warning(f"Failed to determine query tier for cache check: {e}")

        _CACHE_THRESHOLDS = {
            "fast": 0.82,
            "tier2_simple": 0.85,
            "standard": 0.87,
            "tier3_complex": 0.92,
            "deep": 0.92,
        }
        threshold = _CACHE_THRESHOLDS.get(query_tier, settings.semantic_cache_similarity)

        # --- 2. Vector cache (P90 fast path, sub-ms lookup via TurboVec) ---
        # Personalized queries have no user scoping in this tier either — must
        # never read a shared answer generated for a different seeker's context.
        if settings.hybrid_search_enabled and not _is_personalization_eligible(ctx):
            cache_hit = await ctx.coordinator._check_vector_cache(
                cache_key, query_text, threshold=threshold
            )
            if cache_hit is not None:
                SEARCH_PATH_TOTAL.labels(path="p90").inc()
                response, citations, cached_intent = cache_hit
                if not await citations_current(
                    citations, tenant_id=scope_tenant, corpus_id=scope_corpus
                ):
                    return None
                output_check = await container.guardrails.check_output(response)
                final_response = (
                    output_check["moderated_response"] if output_check["blocked"] else response
                )

                if is_indic and final_response != response:
                    final_response = await container.translation.translate_text(
                        text=final_response, source_lang="en", target_lang=preferred_lang
                    )

                record_routing_decision(
                    ctx,
                    RoutingProvenance(
                        layer="CACHE_CHECK",
                        decision="vector_cache_p90",
                        method="turbovec_vector_hit",
                        confidence=1.0,
                        reason="Vector cache fast-path hit",
                    ),
                )
                route_metadata = _cache_route_metadata(ctx, "vector_cache_p90")
                route_metadata["routing_chain"] = list(getattr(ctx, "routing_chain", []))
                result = PipelineResult(
                    final_answer=final_response,
                    intent=cached_intent,
                    meditation_step=0,
                    citations=citations,
                    trace_id=ctx.trace_id,
                    latency_ms=0,
                    model_used=None,  # cached response — no model ran this request
                    model_provider=None,
                    route_decision="vector_cache_p90",
                    cache_hit=True,
                    route_metadata=route_metadata,
                    release_manifest=get_release_manifest().to_dict(),
                )
                ctx.last_stage_status = "cached"
                return result

        SEARCH_PATH_TOTAL.labels(path="p99").inc()

        # --- 3. Exact + Semantic cache ---
        # Both to_thread calls below are wrapped -- unlike every other blocking
        # call in the hot path (retrieval.py), these were unguarded. Found
        # 2026-09-18 ruthless audit (AMK-A-002): under thread-pool exhaustion
        # (RuntimeError: can't start new thread), an unguarded call here
        # propagated uncaught through the whole pipeline and crashed the
        # request instead of degrading to a cache miss -- the asymmetry that
        # made the underlying thread exhaustion (AMK-A-001) a hard outage
        # instead of a graceful slowdown.
        user_id_for_cache = ctx.user_id if ctx.user_id and ctx.user_id != "anonymous" else None
        try:
            cached = await asyncio.to_thread(
                container.exact_cache.get, cache_key, user_id=user_id_for_cache
            )
        except Exception as e:
            logger.warning(f"Exact cache lookup failed (non-fatal, treating as miss): {e}")
            cached = None
        # Shared semantic cache has no user scoping (unlike exact_cache above,
        # which is hashed with user_id when present) — a personalized query
        # must never fall through to it.
        if (
            cached is None
            and not _is_personalization_eligible(ctx)
            and container.semantic_cache
            and container.semantic_cache.is_available
        ):
            try:
                cached = await asyncio.to_thread(
                    container.semantic_cache.get, semantic_query, threshold=threshold
                )
            except Exception as e:
                logger.warning(f"Semantic cache lookup failed (non-fatal, treating as miss): {e}")
                cached = None

            # CQ-003 / T7-04: Teaching answers and abstained/unverified first-person turns
            # must never be served from semantic cache.
            if cached is not None:
                cits = cached.get("citations") or []
                has_unverified_cit = isinstance(cits, list) and any(
                    isinstance(c, dict) and c.get("speaker_verified") is False for c in cits
                )
                is_abstained_cache = (
                    cached.get("grounding_state") == "abstained"
                    or cached.get("route_decision") == "first_person_abstain"
                    or (cached.get("route_metadata") or {}).get("decision")
                    == "first_person_abstain"
                )
                is_cached_teaching = bool(
                    (cached.get("route_metadata") or {}).get("fp_served")
                    or cached.get("answer_evidence")
                    or has_unverified_cit
                    or is_abstained_cache
                    or (
                        isinstance(cached.get("verification"), dict)
                        and cached.get("verification", {}).get("method")
                        in (
                            "first_person_verified",
                            "fp_context_harness",
                            "first_person_exact_cache",
                            "first_person_teaching",
                        )
                    )
                )
                if is_cached_teaching:
                    logger.info(
                        "Semantic cache returned a teaching answer; discarding hit (exact cache only for teachings per CQ-003)"
                    )
                    cached = None

            # Semantic tier is keyed by embedding similarity, not the composite
            # key: an entry stamped under another release/ontology/collection
            # (or an unstamped legacy one) must not be served.
            if cached is not None and cached.get("version_scope") != release_version_scope():
                cached = None

        if cached is not None:
            cached_route = cached.get("route_metadata") or {}
            if not isinstance(cached_route, dict):
                return None
            if cached_route.get("canonical_adapter_enabled") is True:
                return None
            if not await response_evidence_current(
                cached, tenant_id=scope_tenant, corpus_id=scope_corpus
            ) or not await response_evidence_current(
                cached_route, tenant_id=scope_tenant, corpus_id=scope_corpus
            ):
                return None

        if cached is not None:
            REQUEST_COUNT.labels(status="cache_hit").inc()
            cached_response = cached["response"]
            output_check = await container.guardrails.check_output(cached_response)
            final_response = (
                output_check["moderated_response"] if output_check["blocked"] else cached_response
            )

            if is_indic and final_response != cached_response:
                final_response = await container.translation.translate_text(
                    text=final_response, source_lang="en", target_lang=preferred_lang
                )

            record_routing_decision(
                ctx,
                RoutingProvenance(
                    layer="CACHE_CHECK",
                    decision="semantic_cache",
                    method="semantic_cache_hit",
                    confidence=float(threshold),
                    reason="Exact or semantic cache hit",
                ),
            )
            route_metadata = _cache_route_metadata(ctx, "semantic_cache")
            route_metadata["routing_chain"] = list(getattr(ctx, "routing_chain", []))
            result = PipelineResult(
                final_answer=final_response,
                intent=cached.get("intent"),
                meditation_step=cached.get("meditation_step", 0),
                citations=cached.get("citations", []),
                trace_id=ctx.trace_id,
                latency_ms=0,
                model_used=None,  # cached response — no model ran this request
                model_provider=None,
                route_decision="semantic_cache",
                cache_hit=True,
                route_metadata=route_metadata,
                release_manifest=get_release_manifest().to_dict(),
            )
            ctx.last_stage_status = "cached"
            return result
        return None


class CacheUpdateStage(Stage):
    """Post-graph cache update across hot / exact / semantic tiers. Never short-circuits."""

    name = "cache_update"

    async def run(self, ctx: PipelineContext) -> PipelineResult | None:
        if getattr(settings, "first_person_canonical_adapter_enabled", False) is True:
            return None
        if getattr(settings, "latency_benchmark_cache_disabled", False):
            logger.debug("Cache writes disabled for local latency benchmark")
            return None
        if ctx.cache_bypass:
            logger.debug("Cache write skipped: per-request cache_bypass")
            return None
        if ctx.incognito:
            logger.debug("Cache write skipped for incognito request")
            return None
        # Platform copy (support line, safety boundaries) travels beside the answer
        # in route_metadata["safety_notices"], not in the cached text. A replay from
        # hot/exact/semantic cache would return the bare quote without it, so an answer
        # that carried notices is never written here. (The first-person pipeline keeps
        # its own exact cache and re-derives the notices on every request.)
        if (ctx.route_metadata or {}).get("safety_notices"):
            logger.info("Cache write skipped: answer carries safety notices outside its text")
            return None
        cache_key = ctx.cache_key
        semantic_query = (
            f"{ctx.preferred_lang or 'en'}:{ctx.query_for_embedding or ctx.user_msg}".strip()
        )
        final_answer = ctx.final_answer
        intent = ctx.intent
        med_step = ctx.med_step
        citations = ctx.citations
        container = ctx.container
        user_id_for_cache = ctx.user_id if ctx.user_id and ctx.user_id != "anonymous" else None

        # Audit cache updates: never cache fallback/refusal responses, empty results, blocked responses, or errors
        if ctx.is_blocked or ctx.last_stage_status == "error":
            logger.info(
                "Skipping cache update: response was blocked by guardrails or has a stage error status."
            )
            return None

        # P1-BE-3: never cache a known-unfaithful answer — a hallucinated
        # response must not be replayed to every seeker with the same query.
        # The faithfulness verdict lives on ctx.graph_result (the LangGraph
        # generation node's output — generation.py:1795), NOT on ctx.state:
        # GraphStage copies only answer/intent/citations into ctx, so
        # ctx.state would carry no verdict at all. When no verdict was written
        # (non-RAG / no-context / fallback paths), keep the legacy behavior.
        graph_result = ctx.graph_result or {}
        if (
            graph_result.get("grounding_state") == "system_error"
            or graph_result.get("route_decision") == "stores_unavailable"
            or (graph_result.get("verification") or {}).get("method") == "stores_unavailable"
        ):
            logger.info("Skipping cache update: response reflects stores_unavailable/system_error.")
            return None
        verification = graph_result.get("verification") or {}
        partial_evidence = (
            verification.get("method") == "grounded_partial_evidence"
            and verification.get("partial") is True
            and bool(ctx.citations)
        )
        verdict_present = any(
            key in graph_result
            for key in ("is_faithful", "faithfulness_score", "citations_verified")
        )
        if verdict_present:
            if graph_result.get("is_faithful") is False and not partial_evidence:
                logger.info("Skipping cache update: answer failed faithfulness verification.")
                return None
            faithfulness_score = graph_result.get("faithfulness_score")
            if (
                faithfulness_score is not None
                and faithfulness_score < settings.cove_compulsory_threshold
                and not partial_evidence
            ):
                logger.info(
                    "Skipping cache update: faithfulness score %.2f below cache threshold %.2f.",
                    faithfulness_score,
                    settings.cove_compulsory_threshold,
                )
                return None
            if (
                graph_result.get("is_faithful") is None
                and not graph_result.get("citations_verified", False)
                and not partial_evidence
            ):
                # P1-AI-2 semantics: is_faithful None means the verifier was
                # legitimately skipped (fast tier), NOT that the answer failed —
                # but a cited-but-unverified answer (citations_verified=False)
                # must not be cached either: it has no grounding evidence and
                # would be replayed verbatim on the next identical query.
                logger.info(
                    "Skipping cache update: faithfulness unverified and citations not verified."
                )
                return None

        if intent in ["ERROR", "SAFETY_VIOLATION", "ADVERSARIAL", "DISTRESS"]:
            logger.info(f"Skipping cache update: intent '{intent}' is not cacheable.")
            return None

        # cache_key is (language, message) only — no user_id, no tenant_id — and every
        # tier below (hot, exact, semantic, vector) is process- or Redis-wide. But
        # context_engineer conditions the answer on this user's memory_context (core
        # facts + recent turns). Caching such an answer would replay one seeker's
        # private context to the next person who asks the same question.
        # Mirror of CacheCheckStage's read guard above — both sides share the
        # _is_personalization_eligible predicate (single source of truth), driven by
        # the request-level personalization_eligible flag populated before the chain.
        # PERSONALIZATION例外: When user_id is available, the exact cache key includes
        # user_id in its SHA-256 hash, isolating the entry to this user. Shared cache
        # entries are still invalidated (stale shared entries for this key would shadow
        # the user-scoped entry), but the personalized response IS cached under the
        # user-scoped key so subsequent personalized lookups hit cache.
        if _is_personalization_eligible(ctx):
            if user_id_for_cache:
                logger.debug(
                    "Cache update: personalized query — writing to user-scoped exact cache."
                )
                # Invalidate any stale shared entry that would shadow the user-scoped key
                await _invalidate_shared_entries(
                    container, cache_key, semantic_query=semantic_query
                )
                # Fall through to exact_cache.put with user_id below
            else:
                logger.info(
                    "Skipping cache update: response was personalized with user memory_context."
                )
                # A stale SHARED entry for this key (written earlier by a non-personalized
                # answer) must not survive the personalized response: it would be served to
                # the next memory-bearing seeker straight from the cache, shadowing their
                # personalization. Purge it on the skip path so a later shared lookup can
                # never serve a stale cross-user answer.
                await _invalidate_shared_entries(
                    container, cache_key, semantic_query=semantic_query
                )
                return None

        # Mirror of CacheCheckStage's read guard: a response generated under a
        # client-supplied assistant configuration must never enter the shared
        # tiers — it could be replayed for a request with a different effective
        # configuration. The config fingerprint in cache_key means no stale
        # shared entry shares this key, so no invalidation is needed.
        if _is_assistant_config_present(ctx):
            logger.info(
                "Skipping cache update: response used client-supplied assistant configuration."
            )
            return None

        if not isinstance(final_answer, str):
            logger.warning(
                "Skipping cache update: final_answer is %s, not str", type(final_answer).__name__
            )
            return None

        # Canonical matcher, not a local copy of the strings. This list used to
        # be duplicated here and drifted the moment the refusal copy was
        # rewritten -- which would have made refusals CACHEABLE and replayed
        # them to other seekers under the shared (language, message) key.
        from services.voice.register import is_refusal_text

        if is_refusal_text(final_answer):
            logger.debug("Skipping cache update: response is a refusal/abstention.")
            return None

        refusal_indicators = [
            # Live logistics response (intent.py:LIVE_LOGISTICS).
            # It is cheap to regenerate and MUST NOT be cached: the semantic cache would
            # otherwise replay it for teaching queries about Ekam (e.g. "what is Ekam?").
            "i don't have current schedules",
        ]
        ans_lower = final_answer.lower()
        if (
            not final_answer.strip()
            or is_graceful_degradation(final_answer)
            or any(indicator in ans_lower for indicator in refusal_indicators)
        ):
            logger.info("Skipping cache update: response is identified as a fallback/refusal.")
            return None

        # For QUERY or FACTUAL intents, we must have citations to cache
        if intent in ["QUERY", "FACTUAL"] and not citations:
            logger.info("Skipping cache update: query/factual response has no citations.")
            return None

        if intent in ["QUERY", "CASUAL", "FACTUAL"]:
            try:
                if partial_evidence:
                    # A grounded partial is a deterministic excerpt envelope,
                    # not a semantically portable answer. Reusing it for a
                    # paraphrase can silently pair the new question with old
                    # evidence. Keep the latency win for the exact scoped
                    # request (hot + exact Redis) and remove only a matching
                    # legacy semantic entry. The process-local vector cache is
                    # deliberately not written; it is similarity-based and
                    # has no safe evidence/version gate on reads.
                    await _invalidate_shared_entries(
                        container, cache_key, semantic_query=semantic_query
                    )

                # Skip hot_cache for personalized queries — hot_cache is
                # shared across users and has no user-scoping. Only write
                # to exact_cache with user_id for isolation.
                if not _is_personalization_eligible(ctx):
                    hot_cache.put(cache_key, final_answer, citations, ttl=300.0, intent=intent)

                # Update exact cache (Redis)
                await asyncio.to_thread(
                    container.exact_cache.put,
                    query=cache_key,
                    response=final_answer,
                    intent=intent,
                    citations=citations,
                    meditation_step=med_step,
                    user_id=user_id_for_cache,
                )

                # CQ-003 / T7-04: Teaching answers are strictly excluded from semantic and
                # vector caches. Paraphrase similarity creates staleness and cross-seeker attribution
                # risks for spiritual teachings and verbatim quotes. Only exact-match caching is allowed.
                is_teaching = bool(
                    (getattr(ctx, "route_metadata", None) or {}).get("fp_served")
                    or getattr(ctx, "first_person_served", False)
                    or getattr(ctx, "is_teaching_answer", False)
                    or getattr(ctx, "answer_evidence", None)
                    or (
                        isinstance(getattr(ctx, "verification", None), dict)
                        and getattr(ctx, "verification", {}).get("method")
                        in (
                            "first_person_verified",
                            "fp_context_harness",
                            "first_person_exact_cache",
                            "first_person_teaching",
                        )
                    )
                    or (
                        isinstance(getattr(ctx, "graph_result", None), dict)
                        and isinstance(getattr(ctx, "graph_result", {}).get("verification"), dict)
                        and getattr(ctx, "graph_result", {}).get("verification", {}).get("method")
                        in (
                            "first_person_verified",
                            "fp_context_harness",
                            "first_person_exact_cache",
                            "first_person_teaching",
                        )
                    )
                )

                # A partial-evidence response is intentionally excluded from
                # semantic/vector writes. Those tiers are similarity-based and
                # currently have no fresh-evidence/source-version/support gate.
                # Skip semantic/vector writes for personalized queries — both tiers
                # are shared/unscoped, same reasoning as the hot_cache guard above.
                # Also skip for first_person_abstain route decisions: an abstain
                # response has no grounded teaching and must not be cached as a
                # semantic hit — a later identical query must go through the full
                # pipeline so it can retrieve a clip if one becomes available.
                is_fp_abstain = (
                    str(getattr(ctx, "route_decision", "") or "") == "first_person_abstain"
                )
                if (
                    not is_teaching
                    and not partial_evidence
                    and not _is_personalization_eligible(ctx)
                    and not is_fp_abstain
                ):
                    # Update semantic cache using the natural-language query. The
                    # exact cache keeps the composite release/tenant/preferences
                    # key, while semantic search needs the original utterance for
                    # useful paraphrase similarity and language isolation.
                    # Update semantic cache (Qdrant — slowest, guarded)

                    if container.semantic_cache and container.semantic_cache.is_available:
                        await asyncio.to_thread(
                            container.semantic_cache.put,
                            query=semantic_query,
                            response=final_answer,
                            intent=intent,
                            citations=citations,
                            meditation_step=med_step,
                            version_scope=release_version_scope(),
                        )

                # Update local vector cache (P90 fast path). Previously this stage
                # never wrote to TurboQuantCache, so the P90 cache stayed empty and
                # every repeat/similar query missed. Partial evidence is excluded
                # because this tier has no evidence/version gate on reads.
                if (
                    not is_teaching
                    and not partial_evidence
                    and not _is_personalization_eligible(ctx)
                    and not is_fp_abstain
                    and getattr(settings, "hybrid_search_enabled", False)
                ):
                    try:
                        query_text = ctx.query_for_embedding or cache_key
                        embedding = await ctx.coordinator._embed_query(query_text)
                        if embedding is not None:
                            vcache = ctx.coordinator._ensure_vector_cache()
                            # ponytail: must run off the event loop, same as
                            # exact_cache/semantic_cache above — vcache.put() can
                            # trigger a full O(max_size) native index rebuild on
                            # eviction (turboquant_cache.py's _evict_if_full), and
                            # a blocking call here freezes the single worker
                            # process for every other in-flight request. Confirmed
                            # live 2026-07-25: this exact call stalled the process
                            # long enough to fail Railway's health check and
                            # trigger a container restart under benchmark load.
                            await asyncio.to_thread(
                                vcache.put,
                                embedding=embedding,
                                metadata={
                                    "response": final_answer,
                                    "citations": citations,
                                    "intent": intent,
                                    "meditation_step": med_step,
                                    "cache_key": cache_key,
                                    "version_scope": release_version_scope(),
                                },
                            )
                    except Exception as e:
                        logger.warning(f"Vector cache update failed (non-fatal): {e}")
            except Exception as e:
                logger.warning(f"Cache update failed (non-fatal): {e}")
        return None
