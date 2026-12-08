"""Graph stage — LangGraph execution (fast / standard / deep).

Body extracted verbatim from PipelineCoordinator._run_graph. The coalescer
stays on the coordinator and is reached via ``ctx.coordinator.coalescer``;
the graph facade (``container.<variant>_graph``) via ``ctx.container``.
Never short-circuits — writes ctx.graph_result / ctx.graph_latency.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
import uuid
from typing import TYPE_CHECKING, Any

from langgraph.errors import GraphRecursionError

from app.assistant_authorization import resolve_effective_assistant
from app.assistant_registry import resolve_assistant_scope
from app.config import settings
from app.orchestrator_utils import get_expected_keywords, select_graph_for_query
from app.pipeline.result import PipelineResult  # noqa: F401  (re-export hint)
from app.pipeline.stages.base import Stage
from app.release_manifest import get_release_manifest
from rag.graph import create_initial_state
from rag.timeout_utils import TimeoutBudget, budget_var
from services.chat_evidence import TeachingEvidenceUnavailable, run_with_current_teaching_evidence
from services.seeker.consent import requires_current_learning_state
from services.tenant_context import TenantContext
from services.user_profile_service import _is_persistable_user_id

if TYPE_CHECKING:
    from app.pipeline.stages.context import PipelineContext

logger = logging.getLogger(__name__)

from app.language_utils import internal_pipeline_language  # noqa: E402  (re-exported for tests)


def select_general_knowledge_mode(state: dict, routing_question: str) -> bool:
    """Route an unrouted turn to the general lane only when it is not a teaching question.

    An earlier stage (OffTopicStage) that explicitly routed to the teaching
    lane is authoritative: the keyword classifier must not flip a life
    question ("my wife and I fight") to LLM prose (invariant 21). Only an
    unrouted turn falls through to the classifier.
    """
    if bool(state.get("general_knowledge_mode")):
        return True
    if state.get("domain_route") == "teaching":
        return False
    try:
        from app.pipeline.stages.off_topic_stage import is_spiritual_domain_query

        return not is_spiritual_domain_query(routing_question)
    except Exception as exc:
        # SYS-001 remainder: with generated teaching not deliberately allowed, a
        # broken classifier keeps the turn on the teaching lane (a verbatim clip
        # or the static abstain), never the generating general lane.
        from services.fp_fail_closed import fail_closed_active, record_fail_closed

        if fail_closed_active():
            record_fail_closed("domain_classifier_error")
            logger.warning(
                "Domain classifier unavailable; keeping the teaching lane (fail closed): %s",
                type(exc).__name__,
            )
            return False
        logger.warning(
            "Domain classifier unavailable; selecting general-answer mode: %s",
            type(exc).__name__,
        )
        return True


def _assistant_config_fingerprint(assistant: Any, *, is_authed: bool) -> str:
    """Bounded SHA-256 digest of the effective assistant configuration.

    Covers slug, the effective system prompt (M3 gate: dropped for
    unauthenticated requests AND when the slug is not on the server-side
    allowlist — InputGuardrailStage clears assistant.system_prompt in both
    cases before this runs), and knowledge_tags. Raw prompt text never enters
    the key — only the first 16 hex chars of the digest. Two requests with
    different effective configurations can never coalesce onto the same key.
    Non-str attrs (e.g. mocks in tests) degrade to "" and never raise.
    """
    slug = getattr(assistant, "slug", None)
    system_prompt = getattr(assistant, "system_prompt", None) if is_authed else None
    tags = getattr(assistant, "knowledge_tags", None)
    if not isinstance(tags, (list, tuple, set)):
        tags = []
    config_text = "|".join(
        [
            slug if isinstance(slug, str) else "",
            system_prompt if isinstance(system_prompt, str) else "",
            ",".join(sorted(t for t in tags if isinstance(t, str))),
        ]
    )
    return hashlib.sha256(config_text.encode("utf-8")).hexdigest()[:16]


def _attachment_context_from_request(request: object) -> str:
    """Return only validated string evidence from a chat request."""
    value = getattr(request, "attachment_context", None)
    return value if isinstance(value, str) else ""


def _coalesce_key(
    user_id: str,
    session_id: str,
    lang_code: str,
    user_msg_en: str,
    history_hash: str,
    config_fingerprint: str = "",
    meditation_step: int = 0,
    attachment_fingerprint: str = "",
    personalize_fingerprint: str = "",
) -> str:
    """Build the coalescer key for a graph run.

    P1-BE-7: the raw user message is never embedded — it is unbounded, may
    carry PII, and varies across locales. A bounded, deterministic SHA-256
    digest (first 16 hex chars) keeps coalescing semantics identical while
    keeping user text out of cache keys. The assistant-config fingerprint
    (also bounded) and meditation_step scope the key so runs under different
    effective assistant configurations or meditation steps never coalesce.

    T-B14: a validated personalize turn carries its clip identity as a bounded
    digest too — the prompt text is identical for every clip, so without this
    two clips personalized in the same session would coalesce onto one run.
    """
    digest = hashlib.sha256(user_msg_en.encode("utf-8")).hexdigest()[:16]
    tenant_digest = hashlib.sha256(TenantContext.get().encode()).hexdigest()[:16]
    return (
        f"{tenant_digest}:{user_id}:{session_id}:{lang_code}:{digest}:{history_hash}:"
        f"{config_fingerprint}:{meditation_step}:{attachment_fingerprint}:"
        f"{personalize_fingerprint}"
    )


class GraphStage(Stage):
    """Run the LangGraph pipeline via the selected graph strategy facade."""

    name = "langgraph"

    async def run(self, ctx: PipelineContext) -> PipelineResult | None:
        # ponytail: body of _run_graph verbatim (self -> ctx.coordinator / ctx.container)
        user_msg_en = ctx.state["user_msg_en"]
        chat_history_en = ctx.state["chat_history_en"]
        meditation_step = ctx.meditation_step
        lang_detection = ctx.state.get("lang_detection")
        memory_context = ctx.state.get("memory_context", "")
        canonical_memory_evidence = ctx.state.get("canonical_memory_evidence", "")
        proactive_data = ctx.proactive_data or ctx.state.get("proactive_serene_mind")
        chat_body = ctx.request
        stream_queue = ctx.stream_queue
        container = ctx.container
        coalescer = ctx.coordinator.coalescer

        async def run():
            assistant = getattr(chat_body, "assistant", None)
            _user = ctx.user or {}
            requested_slug = getattr(assistant, "slug", None)
            resolution = None
            if ctx.assistant_scope is not None and requested_slug:
                scope = ctx.assistant_scope
                _persona = getattr(assistant, "system_prompt", None)
            else:
                resolution = await resolve_effective_assistant(requested_slug, _user, container)
                if resolution is None and requested_slug:
                    logger.warning(
                        "Rejecting assistant without authorized scope: %r", requested_slug
                    )
                    requested_slug = None
                    scope = resolve_assistant_scope(None)
                    if assistant is not None:
                        assistant.system_prompt = None
                        assistant.knowledge_tags = []
                    _persona = None
                elif resolution is not None:
                    requested_slug = resolution.slug
                    scope = resolution.scope
                    if assistant is not None:
                        assistant.system_prompt = resolution.system_prompt
                        assistant.knowledge_tags = list(resolution.knowledge_tags)
                    _persona = resolution.system_prompt
                else:
                    scope = resolve_assistant_scope(None)
                    _persona = None
            initial_state = create_initial_state(
                question=user_msg_en,
                chat_history=chat_history_en,
                meditation_step=meditation_step,
                # ctx.trace_id (not the HTTP correlation id) — this is the id that
                # becomes chat_queries.id (orchestrator.py/stream_orchestrator.py
                # pass result.trace_id as query_id) and ChatResponse.trace_id.
                # Node-level telemetry keys off GraphState["request_id"]
                # (_persist_trace_span writes trace_spans.query_id from it), so
                # seeding it from the correlation id instead — an unrelated
                # per-HTTP-request uuid4, truncated to 8 chars by default and
                # never reconciled with trace_id — made every trace_spans insert
                # fail the column's UUID NOT NULL constraint and get silently
                # swallowed, and even a full-length id would never join back to
                # its chat_queries row (production-audit finding OBS-1).
                request_id=ctx.trace_id,
                assistant_slug=requested_slug,
                knowledge_tags=list(getattr(assistant, "knowledge_tags", []) or []),
                assistant_system_prompt=_persona,
            )
            initial_state["corpus_id"] = scope.corpus_id
            initial_state["teacher_id"] = scope.teacher_id
            t_start = float(getattr(ctx, "start_time", 0.0) or time.monotonic())
            initial_state["start_time"] = t_start
            initial_state["turn_start_time"] = t_start
            # Mode 2 Grounded Synthesis: forward eligible first-person speech spans
            # from FirstPersonBridgeStage into initial graph state for synthesis & verification
            if getattr(settings, "first_person_grounded_synthesis_enabled", False):
                fp_clips = (ctx.state or {}).get("first_person_related_clips")
                if fp_clips and isinstance(fp_clips, list):
                    initial_state["first_person_related_clips"] = list(fp_clips)
            # T-B14: a validated personalize turn carries the server-looked-up
            # served clip (PersonalizeStage stashed it on ctx.state). Seed it
            # into graph state so the first-person entry router yields, and
            # ground retrieval/generation on the clip text — the bare prompt
            # ("Please personalize this teaching for me.") carries no
            # retrievable content of its own.
            personalize_clip = None
            # Routing input: personalize turns route on the grounded question —
            # the bare prompt ("Please personalize this teaching for me.") has
            # no content for keyword extraction, intent classification, or
            # graph selection to read.
            routing_question = user_msg_en
            _stashed_clip = (ctx.state or {}).get("personalize_clip")
            if (
                isinstance(_stashed_clip, dict)
                and str(_stashed_clip.get("verbatim_text") or "").strip()
            ):
                from app.pipeline.stages.personalize_stage import (
                    personalize_grounded_question,
                )

                personalize_clip = dict(_stashed_clip)
                initial_state["personalize_clip"] = personalize_clip
                routing_question = personalize_grounded_question(user_msg_en, personalize_clip)
                initial_state["question"] = routing_question

                # DEF-R2-01: Construct synthetic personalize_doc per interface contract
                personalize_doc = {
                    "text": str(personalize_clip.get("verbatim_text") or "").strip(),
                    "title": personalize_clip.get("title") or "Served Teaching",
                    "source_url": personalize_clip.get("source_url")
                    or f"https://www.youtube.com/watch?v={personalize_clip.get('video_id')}",
                    "video_id": personalize_clip.get("video_id"),
                    "point_id": personalize_clip.get("point_id"),
                    "speaker": personalize_clip.get("speaker"),
                    "teacher_id": personalize_clip.get("teacher_id"),
                    "is_verbatim": True,
                    "knowledge_source": "personalize_clip",
                    "rerank_score": 1.0,
                }
                initial_state["documents"] = [personalize_doc]

            # Determine route only after the personalized grounded question is
            # finalized. Unknown/non-doctrinal questions default to general
            # answering; classifier failure must not trap users in closed-corpus
            # abstention or an unrelated first-person teacher clip.
            general_knowledge_mode = select_general_knowledge_mode(
                ctx.state or {}, routing_question
            )
            initial_state["general_knowledge_mode"] = general_knowledge_mode
            # Preserve the pre-graph semantic decision. In particular, a
            # time-sensitive Jev route must not lose needs_web_search when this
            # stage reuses preclassified intent and skips the later Jev call.
            domain_route = (ctx.state or {}).get("domain_route")
            if domain_route:
                initial_state["domain_route"] = domain_route
            if "needs_web_search" in (ctx.state or {}):
                initial_state["needs_web_search"] = bool(ctx.state["needs_web_search"])
            seeker_language = lang_detection.primary.value if lang_detection else "en"
            initial_state["seeker_language"] = seeker_language
            initial_state["detected_language"] = internal_pipeline_language(
                seeker_language, getattr(ctx, "user_msg", "") or "", user_msg_en
            )
            if lang_detection and getattr(lang_detection, "is_codemixed", False):
                initial_state["codemix_preference"] = True
            initial_state["memory_context"] = memory_context
            initial_state["canonical_memory_evidence"] = canonical_memory_evidence
            if "seeker_guidance" in (ctx.state or {}):
                initial_state["seeker_guidance"] = ctx.state["seeker_guidance"]
            if "seeker_context" in (ctx.state or {}):
                initial_state["seeker_context"] = ctx.state["seeker_context"]
            initial_state["user_id"] = ctx.user_id or "anonymous"
            initial_state["stable_session_id"] = ctx.stable_session_id or "anonymous"
            # Attachment evidence is a per-turn input, separate from personal memory.
            # The generation layer labels it as untrusted material and never persists it.
            attachment_context = _attachment_context_from_request(chat_body)
            initial_state["attachment_context"] = attachment_context or None
            initial_state["expected_keywords"] = get_expected_keywords(routing_question)

            # User profile personalization fields for generation prompt. Reuse the
            # profile already fetched (and total_conversations-incremented) by
            # prepare_user_memory in the orchestrator — avoids a duplicate
            # get_or_create_profile round trip for every request.
            _profile = ctx.state.get("user_profile")
            if _profile:
                initial_state["persisted_spiritual_level"] = _profile.spiritual_level.value
                initial_state["total_conversations"] = _profile.total_conversations
                initial_state["total_meditations_completed"] = _profile.total_meditations_completed
                initial_state["codemix_preference"] = (
                    initial_state.get("codemix_preference", False) or _profile.codemix_preference
                )
                initial_state["last_distress_assessment"] = _profile.last_distress_assessment
                initial_state["topics_of_interest"] = list(_profile.topics_of_interest or [])
                initial_state["favorite_teachings"] = list(_profile.favorite_teachings or [])
            # distress_history is computed by prepare_user_memory in the orchestrator
            # and passed through PipelineContext.state
            initial_state["distress_history"] = ctx.state.get("distress_history", [])
            if proactive_data:
                initial_state["proactive_serene_mind"] = proactive_data

            if settings.ab_testing_enabled and random.random() < settings.ab_testing_ratio:
                initial_state["ab_model"] = "krutrim"
            else:
                initial_state["ab_model"] = "primary"

            # Establish admission deadline propagation as remaining time budget
            elapsed_admission = (
                max(0.0, time.time() - ctx.start_time)
                if getattr(ctx, "start_time", 0.0) > 0
                else 0.0
            )
            remaining_budget = max(0.0, float(settings.pipeline_timeout) - elapsed_admission)
            budget = TimeoutBudget(total_budget=remaining_budget)
            token = budget_var.set(budget)

            # Reuse CacheCheckStage's preclassification when available. Direct
            # stage callers and cache-disabled requests still classify here.
            # Intent always reads the BARE prompt, never the grounded question:
            # the grounded question embeds the wrapper + verbatim clip (long,
            # multi-sentence), which structurally trips the on-device
            # classifier's long/multi-sentence bypass (>15 words or >2
            # sentences → None) — leaving intent unset and forcing the graph's
            # full intent_router path over clip text (extra latency and intent
            # drift). Keywords and graph selection below still ground on the
            # full grounded question (routing_question).
            on_device_started = time.perf_counter()
            if ctx.preclassified_intent:
                on_device_result = (
                    ctx.preclassified_intent,
                    ctx.preclassified_tier or "standard",
                    ctx.preclassified_reason or "preclassified",
                )
            else:
                from rag.nodes.on_device_intent import classify_with_reason

                # Intent always reads the bare prompt (user_msg_en), never a
                # split of the grounded question: the wrapper split breaks
                # when the bare prompt itself contains "\n\n" (only its first
                # paragraph would be classified) and when the clip text
                # contains the separator. user_msg_en IS the bare prompt in
                # both branches — routing_question only adds the wrapper.
                intent_question = user_msg_en
                on_device_result = await asyncio.to_thread(classify_with_reason, intent_question)
            logger.info(
                "GRAPH_ROUTING_TIMING trace_id=%s phase=on_device_intent duration_ms=%.1f reused=%s",
                ctx.trace_id,
                (time.perf_counter() - on_device_started) * 1000,
                bool(ctx.preclassified_intent),
            )
            detected_intent = on_device_result[0] if on_device_result else None
            if detected_intent:
                initial_state["intent"] = detected_intent
                # Preserve the exact preclassification tier when CacheCheckStage
                # or the ambiguity resolver supplied one. Falling back to an
                # intent-derived tier here previously discarded that result.
                if ctx.preclassified_intent and ctx.preclassified_tier:
                    initial_state["query_tier"] = ctx.preclassified_tier
                elif initial_state.get("query_tier") is None:
                    initial_state["query_tier"] = (
                        "tier2_simple"
                        if detected_intent in ("CASUAL", "FACTUAL", "DISTRESS", "MEDITATION")
                        else "tier3_complex"
                    )

            # Kill #7: reuse query tier already determined by CacheCheckStage to avoid
            # a redundant select_graph_for_query call. Falls back to calling it only
            # if the cache stage didn't run (e.g., cache disabled).
            tier_for_graph = initial_state.get("query_tier", "standard")
            route_decision_method = "cache_tier_reuse"
            if (
                ctx.detected_query_tier is not None
                and detected_intent != "DISTRESS"
                and not personalize_clip
            ):
                # Fast path: CacheCheckStage already ran select_graph_for_query — reuse result.
                # Honor the on-device classifier's fast-tier decision; the cache stage runs
                # before intent classification and can over-classify simple queries.
                #
                # Exception: a CacheCheckStage "deep" result comes from a deterministic
                # regex match (compare/contrast/difference between/relationship between —
                # see HEURISTIC_DEEP_PATTERNS), a stronger complexity signal than the
                # on-device classifier's coarse intent-based tier guess. Letting
                # tier_for_graph="tier2_simple" force "fast" here silently dropped
                # genuinely comparative/multi-hop queries onto the fast graph, which
                # skips grade_documents/verify_answer/extract_citations entirely.
                if ctx.detected_query_tier == "deep":
                    graph_variant = "deep"
                else:
                    graph_variant = (
                        ctx.detected_query_tier
                        if tier_for_graph not in ("fast", "tier2_simple")
                        else "fast"
                    )
            else:
                route_decision_method = "graph_selector"
                graph_selection_started = time.perf_counter()
                # A coarse factual tier is an admission hint, not a complexity
                # verdict. Let the selector inspect the full query shape so
                # comparison, temporal, multi-part, and deep cues can choose
                # the quality graph. Casual and meditation paths retain their
                # bounded tier2 route; distress is guarded below on the full
                # graph.
                selector_tier = tier_for_graph
                if detected_intent in ("FACTUAL", "QUERY") and selector_tier in (
                    "fast",
                    "tier2_simple",
                ):
                    selector_tier = None
                graph_variant = await select_graph_for_query(
                    routing_question,
                    container=container,
                    detected_intent=detected_intent,
                    query_tier=selector_tier,
                )
                logger.info(
                    "GRAPH_ROUTING_TIMING trace_id=%s phase=graph_selection variant=%s duration_ms=%.1f",
                    ctx.trace_id,
                    graph_variant,
                    (time.perf_counter() - graph_selection_started) * 1000,
                )

            # Explicit check to preserve full RAG/guardrail path for DISTRESS
            if detected_intent == "DISTRESS" and graph_variant == "fast":
                graph_variant = "standard"
                initial_state["query_tier"] = "standard"

            # Only set query_tier if on-device didn't already set it
            if "query_tier" not in initial_state or initial_state.get("query_tier") is None:
                initial_state["query_tier"] = graph_variant
            elif graph_variant != "fast" and initial_state["query_tier"] in (
                "fast",
                "tier2_simple",
            ):
                # Divergence guard: graph_variant is the tier CacheCheckStage's
                # intent-blind classifier actually resolved (it catches deep
                # patterns like "difference between" that the on-device
                # classifier's coarser FACTUAL/CASUAL guess misses). Every
                # in-graph gate (grade_documents, retrieval depth,
                # verify_answer) reads state["query_tier"], not graph_variant
                # -- left at "tier2_simple" it self-bypasses real grading and
                # verification even while running the standard/deep graph.
                # Promote to the tier matching the graph actually selected:
                # "deep" graph_variant means tier4_deep-gated logic
                # (deep_contradiction_gate, route_after_verification) must
                # see "tier4_deep", not the "standard" that was previously
                # used for both -- that silently downgraded deep queries out
                # of their own tier's extra verification pass.
                initial_state["query_tier"] = (
                    "tier4_deep" if graph_variant == "deep" else "standard"
                )

            requested_graph_variant = graph_variant
            selected_graph = getattr(container, f"{graph_variant}_graph")

            # Verify the fast_graph definition contains the distress/quality-gate nodes before allowing fast routing
            if graph_variant == "fast":
                required_nodes = ["handle_distress_check", "handle_distress"]
                if not hasattr(selected_graph, "nodes") or not all(
                    node in selected_graph.nodes for node in required_nodes
                ):
                    logger.warning(
                        "fast_graph is missing required distress/quality-gate nodes! Routing to standard graph instead."
                    )
                    graph_variant = "standard"
                    selected_graph = container.standard_graph
                    initial_state["query_tier"] = "standard"

            # Warmup-alias honesty: ContainerBuilder aliases standard/deep to
            # the fast graph object until _warm_optional_graphs swaps in the
            # real compiled graphs. Reporting "standard"/"deep" while the fast
            # object actually ran corrupts telemetry/evals, so downgrade the
            # reported variant (and tier gates) to what actually executes.
            warmup_downgraded = False
            if graph_variant in ("standard", "deep"):
                try:
                    fast_graph = container.fast_graph
                except AttributeError:
                    fast_graph = None
                if fast_graph is not None and selected_graph is fast_graph:
                    logger.info(
                        "Graph warmup alias: requested %s but serving fast graph; reporting fast",
                        graph_variant,
                    )
                    graph_variant = "fast"
                    initial_state["query_tier"] = "tier2_simple"
                    warmup_downgraded = True

            # This manifest is internal-only and intentionally contains enums,
            # booleans, and a release policy id—not prompts, memory, or graph state.
            policy_version = get_release_manifest().to_dict().get("policy_version", "unknown")
            ctx.route_metadata.update(
                {
                    "requested_variant": str(ctx.detected_query_tier or tier_for_graph)[:32],
                    "requested_graph_variant": str(requested_graph_variant)[:32],
                    "selected_variant": str(graph_variant)[:32],
                    "warmup_downgraded": bool(warmup_downgraded),
                    "detected_cache_tier": str(ctx.detected_query_tier or "unknown")[:32],
                    "normalized_query_tier": str(initial_state.get("query_tier") or "unknown")[:32],
                    "on_device_intent": str(detected_intent or "unknown")[:32],
                    "decision_method": route_decision_method,
                    "policy_version": str(policy_version)[:128],
                }
            )
            try:
                import uuid

                user_id = ctx.user_id or str(uuid.uuid4())
                session_id = getattr(chat_body, "session_id", None) or str(uuid.uuid4())
                config = {
                    "recursion_limit": 60,
                    "configurable": {
                        "user_id": user_id,
                        "session_id": session_id,
                        # Plug-and-play: the first_person pipeline node needs
                        # the request PipelineContext (container, language,
                        # routing chain) — same pass-through pattern as
                        # stream_queue.
                        "pipeline_ctx": ctx,
                        **({"stream_queue": stream_queue} if stream_queue else {}),
                    },
                }
                graph_invoke_started = time.perf_counter()
                graph_result = await selected_graph.ainvoke(initial_state, config=config)
                logger.info(
                    "GRAPH_ROUTING_TIMING trace_id=%s phase=graph_invoke variant=%s duration_ms=%.1f",
                    ctx.trace_id,
                    graph_variant,
                    (time.perf_counter() - graph_invoke_started) * 1000,
                )
                # Plug-and-play claim: the first_person node puts its
                # PipelineResult in graph state; unwrap it to a top-level
                # PipelineResult so the coalescer's existing dataclass
                # round-trip (type marker in _serialize_result) applies and
                # the outer stage can short-circuit the chain below.
                if isinstance(graph_result, dict):
                    fp_claim = graph_result.get("first_person_result")
                    if fp_claim is not None:
                        return fp_claim
                return graph_result
            except GraphRecursionError as e:
                logger.warning(f"Graph recursion limit reached ({e}). Returning fallback response.")
                return {
                    **initial_state,
                    "final_answer": "The Guru needs broader context to answer this question. Please try rephrasing.",
                    "intent": "QUERY",
                    "citations": [],
                }
            finally:
                budget_var.reset(token)

        user_id = ctx.user_id or str(uuid.uuid4())
        session_id = getattr(chat_body, "session_id", None) or str(uuid.uuid4())
        history_hash = hashlib.md5(
            str([m["content"] for m in chat_history_en[-4:]]).encode(), usedforsecurity=False
        ).hexdigest()[:8]
        # Coalesce identity: bounded fingerprint of the effective assistant
        # configuration (M3 gate: system_prompt only for authenticated users)
        # plus meditation_step, so runs under different effective configurations
        # or steps never coalesce onto the same key. Raw prompt text never
        # enters the key — the fingerprint is a bounded digest.
        assistant = getattr(chat_body, "assistant", None)
        _user = ctx.user or {}
        _is_authed = (
            bool(_user.get("id"))
            and _user.get("id") != "anonymous"
            and not str(_user.get("id")).startswith("anon:")
            and not _user.get("is_anonymous")
        )
        config_fp = _assistant_config_fingerprint(assistant, is_authed=_is_authed)
        attachment_context = _attachment_context_from_request(chat_body)
        attachment_fp = hashlib.sha256(attachment_context.encode("utf-8")).hexdigest()[:16]
        # T-B14: scope concurrent personalize runs by clip identity — the
        # prompt text is identical for every clip. Bounded digest only.
        _pers_clip = (ctx.state or {}).get("personalize_clip")
        if isinstance(_pers_clip, dict) and _pers_clip.get("video_id"):
            personalize_fp = hashlib.sha256(
                f"{_pers_clip.get('video_id')}|{_pers_clip.get('start_ms')!r}".encode()
            ).hexdigest()[:16]
        else:
            personalize_fp = ""
        elapsed_admission = (
            max(0.0, time.time() - ctx.start_time) if getattr(ctx, "start_time", 0.0) > 0 else 0.0
        )
        remaining_timeout = max(0.0, float(settings.pipeline_timeout) - elapsed_admission)
        start_lat = time.time()
        try:
            # P1-BE-7: coalesce key carries a bounded digest, never raw user text.
            lang_code = lang_detection.primary.value if lang_detection else "en"
            if remaining_timeout <= 0.0:
                raise TimeoutError(
                    "Pipeline admission deadline expired before GraphStage execution"
                )
            from app.pipeline.stages.cache_stage import _cache_scope_from_ctx

            _scope = _cache_scope_from_ctx(ctx)
            bypass_reuse = (
                ctx.incognito is True
                or ctx.cache_bypass is True
                or requires_current_learning_state(ctx.user_id)
            )
            work = (
                run()
                if bypass_reuse
                else run_with_current_teaching_evidence(
                    coalescer,
                    _coalesce_key(
                        user_id,
                        session_id,
                        lang_code,
                        user_msg_en,
                        history_hash,
                        config_fp,
                        meditation_step,
                        attachment_fp,
                        personalize_fp,
                    ),
                    run,
                    # Same trusted scope the cache stage checks with (Astra finding 1).
                    tenant_id=_scope[0],
                    corpus_id=_scope[1],
                )
            )
            result = await asyncio.wait_for(work, timeout=remaining_timeout)
        except TeachingEvidenceUnavailable:
            return PipelineResult(
                final_answer="The teaching evidence is no longer available. Please try again.",
                intent="ERROR",
                route_decision="evidence_unavailable",
            )
        except TimeoutError:
            logger.warning(
                f"Pipeline deadline ({remaining_timeout:.1f}s remaining of {settings.pipeline_timeout}s) exceeded. Returning graceful fallback."
            )
            fallback = {
                "final_answer": "The Guru took too long to respond. Please try again.",
                # intent kept as "QUERY" (code-review finding, 2026-09-05):
                # changing it to "TIMEOUT" risked breaking any downstream
                # consumer branching on intent=='QUERY' or lacking a case for
                # a brand-new enum value. route_decision="timeout" below is
                # additive and carries the same information safely.
                "intent": "QUERY",
                "route_decision": "timeout",
                "citations": [],
            }
            ctx.graph_result = fallback
            ctx.graph_latency = int((time.time() - start_lat) * 1000)
            ctx.final_answer = fallback["final_answer"]
            ctx.intent = fallback["intent"]
            ctx.med_step = 0
            ctx.citations = []
            return None
        if isinstance(result, PipelineResult):
            # Plug-and-play short-circuit parity: an FP-served answer returns
            # here WITHOUT touching ctx.graph_result / graph_latency — exactly
            # what the pre-cutover FirstPersonBridgeStage short-circuit left
            # behind — so every downstream stage (translation, tone, output
            # guardrails, memory, cache, result assembly) is skipped as before.
            return result
        ctx.graph_result = result
        ctx.graph_latency = int((time.time() - start_lat) * 1000)

        # ponytail: post-graph field extraction from execute() verbatim
        final_answer = (
            result.get("final_answer")
            or "The Guru is unable to answer this question. Please try again."
        )
        intent = result.get("intent", "CASUAL")
        if intent == "FACTUAL":
            intent = "QUERY"
        ctx.final_answer = final_answer
        ctx.intent = intent
        ctx.med_step = result.get("meditation_step", 0)
        ctx.citations = result.get("citations", [])

        # T-B14: a validated personalize turn leaves the general graph labelled
        # as personalization — not the teacher's verbatim voice — with the
        # served clip pinned as the primary citation. Downstream stages
        # (translation, tone, output guardrails, memory, cache, assembly) still
        # run normally on the marked answer.
        _mark_clip = (ctx.state or {}).get("personalize_clip")
        if isinstance(_mark_clip, dict) and str(_mark_clip.get("verbatim_text") or "").strip():
            from app.pipeline.stages.personalize_stage import apply_personalize_marking

            apply_personalize_marking(ctx, _mark_clip)

        # Persist updated spiritual level from generation node's blended classification.
        # Reuses the profile stashed in ctx.state (fetched once by prepare_user_memory)
        # instead of a second get_or_create_profile round trip.
        updated_level = result.get("updated_spiritual_level")
        _prof = ctx.state.get("user_profile")
        if (
            updated_level
            and container.user_profile
            and _prof
            and _is_persistable_user_id(ctx.user_id)
        ):
            try:
                from services.user_profile_service import SpiritualLevel

                _prof.spiritual_level = SpiritualLevel(updated_level)
                await container.user_profile.update_profile(_prof)
            except Exception as _persist_err:
                logger.debug("Spiritual level persistence failed (non-fatal): %s", _persist_err)

        # Capture recommended_course slug for downstream use
        rc = result.get("recommended_course")
        if rc:
            ctx.state["recommended_course"] = rc

        return None
