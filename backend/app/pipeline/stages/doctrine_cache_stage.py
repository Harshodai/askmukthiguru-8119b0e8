"""Doctrine cache fast-path stage.

Checks DoctrineCache before running the heavy RAG graph pipeline.
If the query is a known doctrine question (exact or fuzzy match),
returns a pre-canned answer immediately, bypassing all downstream stages.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging

from app.config import settings
from app.pipeline.result import PipelineResult
from app.pipeline.stages.base import Stage
from app.release_manifest import get_release_manifest
from app.route_taxonomy import RoutingProvenance, record_routing_decision

logger = logging.getLogger(__name__)


class DoctrineCacheStage(Stage):
    """Fast-path stage using DoctrineCache for known spiritual questions.

    Default disabled (DOCTRINE_CACHE_ENABLED=false): even with a curated,
    fully-cited FAQ file/table loaded, this bypasses retrieval and
    verification, which tanks ruthless benchmark scores. Enable only after
    curating a high-quality FAQ source — DoctrineCache.lookup() refuses to
    return any entry lacking structured citations, so there is no config-drift
    path back to an uncited answer (OH-P0-01).
    """

    name = "doctrine_cache"

    async def run(self, ctx) -> PipelineResult | None:  # noqa: ANN001  — ctx: PipelineContext
        from services.chat_evidence import citations_current
        from services.seeker.consent import requires_current_learning_state

        if getattr(settings, "latency_benchmark_cache_disabled", False):
            logger.debug("Doctrine cache disabled for local latency benchmark")
            return None
        if not getattr(settings, "doctrine_cache_enabled", False):
            return None
        # Same per-request bypasses as CacheCheckStage: a doctrine hit is a
        # cached answer, so an evaluation cold path or an incognito chat skips it.
        if getattr(ctx, "cache_bypass", False) is True or getattr(ctx, "incognito", False) is True:
            return None
        if requires_current_learning_state(getattr(ctx, "user_id", None)):
            return None
        # A fuzzy answer cache cannot preempt current or contextual safety
        # assessment. Screen both the current turn and recent user messages
        # before returning a hit; the full DistressStage remains authoritative.
        from app.pipeline.stages.distress_stage import has_crisis_keywords

        state = getattr(ctx, "state", None) or {}
        current_texts = (getattr(ctx, "user_msg", ""), state.get("user_msg_en"))
        if any(has_crisis_keywords(str(t or "")) for t in current_texts):
            return None
        for message in (getattr(ctx, "chat_body_messages", None) or [])[-8:]:
            role = (
                message.get("role", "")
                if isinstance(message, dict)
                else getattr(message, "role", "")
            )
            text = (
                message.get("content", "")
                if isinstance(message, dict)
                else getattr(message, "content", "")
            )
            if role in ("user", "human") and text and has_crisis_keywords(str(text)):
                return None

        # The teaching FAQ has no user intent or identity in its key. Never
        # serve a teacher answer for a recognized general task or an unknown
        # question, even when the optional old off-topic handler is disabled.
        # This is a cache-integrity boundary, not a refusal policy.
        try:
            from app.pipeline.stages.off_topic_stage import is_spiritual_domain_query

            if not any(is_spiritual_domain_query(str(t or "")) for t in current_texts):
                return None
        except Exception as exc:
            logger.debug("Doctrine cache domain guard failed closed: %s", type(exc).__name__)
            return None
        doctrine_cache = getattr(ctx.container, "doctrine_cache", None) if ctx.container else None
        if doctrine_cache is None:
            return None

        hit = doctrine_cache.lookup(ctx.user_msg)
        if not hit:
            return None
        answer = hit.answer
        citations = hit.citations
        from app.pipeline.stages.cache_stage import _cache_scope_from_ctx

        # Same tenant/corpus scope CacheCheckStage applies (INT-09): a global FAQ
        # entry must not serve citations outside the request's governed scope.
        scope_tenant, scope_corpus = _cache_scope_from_ctx(ctx)
        if not await citations_current(citations, tenant_id=scope_tenant, corpus_id=scope_corpus):
            return None

        # This stage short-circuits before TranslationStage ever runs (same
        # gap fixed in distress_stage.py's crisis-preemption path) — an Indic
        # user would otherwise get the canned English doctrine answer verbatim.
        if getattr(ctx, "is_indic", False):
            try:
                translation_timeout = max(1.0, settings.node_timeout_fast - 2.0)
                translated = await asyncio.wait_for(
                    ctx.container.translation.translate_text(
                        text=answer, source_lang="en", target_lang=ctx.preferred_lang
                    ),
                    timeout=translation_timeout,
                )
                answer = translated
            except TimeoutError:
                logger.warning(
                    "DoctrineCache translation timed out for Indic request; preserving English answer"
                )
            except Exception as e:
                logger.warning("DoctrineCache translation failed for Indic request: %s", e)

        from app.metrics import CACHE_OPERATIONS

        CACHE_OPERATIONS.labels(cache_type="doctrine", result="hit").inc()

        query_token = hashlib.sha256(str(ctx.user_msg or "").encode("utf-8")).hexdigest()[:12]
        logger.info("DoctrineCache fast-path hit for: query_token=%s", query_token)

        record_routing_decision(
            ctx,
            RoutingProvenance(
                layer="DOCTRINE_CACHE",
                decision="doctrine_cache",
                method="doctrine_cache_hit",
                confidence=1.0,
                reason="Pre-compiled doctrine FAQ cache hit",
            ),
        )
        # cache_hit=True also makes the coordinator patch in the real latency.
        # citations come from the matched entry itself — DoctrineCache.lookup()
        # never returns an entry without them (audit finding OH-P0-01).
        return PipelineResult(
            final_answer=answer,
            # Reverted to the pre-existing "doctrine" value (code-review
            # finding, 2026-09-05): silently renaming to "FACTUAL" risked
            # breaking any existing consumer checking for the literal string
            # "doctrine" on this hit path with no compile-time warning.
            intent="doctrine",
            trace_id=getattr(ctx, "trace_id", "doctrine-hit"),
            latency_ms=0,
            citations=citations,
            route_decision="doctrine_cache",
            route_metadata={
                "requested_variant": "doctrine",
                "selected_variant": "doctrine_cache",
                "decision_method": "doctrine_cache_hit",
                "routing_chain": list(getattr(ctx, "routing_chain", [])),
            },
            cache_hit=True,
            release_manifest=get_release_manifest().to_dict(),
        )
