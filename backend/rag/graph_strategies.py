"""
Mukthi Guru — Graph Strategy Pattern

Allows different graph construction strategies (fast, standard, deep)
to be selected at runtime without modifying the graph builder code.

Design Patterns:
  - Strategy Pattern: GraphStrategy ABC with concrete implementations
  - Open/Closed: New graph variants added without changing existing code

This module now contains the actual graph wiring logic.  The strategy
classes import nodes and assemble the LangGraph themselves, eliminating
the previous reverse dependency (strategies → graph.py).
"""

from __future__ import annotations

import abc
import asyncio
import logging
import time
from functools import lru_cache
from typing import TYPE_CHECKING, Optional

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from app.config import settings
from app.constants import IntentType
from rag.nodes import (
    agentic_graph_traversal,
    context_engineer,
    cross_teacher_reasoning,
    enrich_context,
    extract_citations,
    first_person_node,
    format_final_answer,
    generate_answer,
    grade_documents,
    handle_casual,
    handle_distress,
    handle_distress_check,
    handle_fallback,
    handle_meditation,
    init_services,
    intent_router,
    navigate_and_hyde,
    reflect_on_answer,
    regenerate_gate,
    rerank_documents,
    retrieve_documents,
    rewrite_query,
    web_search_node,
)
from rag.nodes.intent import route_after_grading
from rag.nodes.utils import max_rewrites_for_state
from rag.nodes.verification import combined_grade_and_verify
from rag.pipeline_registry import make_entry_router
from rag.resolve_followup import resolve_followup
from rag.states import GraphState
from services.lettuce_detect_service import LettuceDetectService


def route_after_intent_fast(state: GraphState) -> str:
    """Route after intent classification in the fast pipeline (bypasses retrieval for distress)."""
    intent = state.get("intent", "CASUAL")
    needs_web_search = state.get("needs_web_search", False)
    if intent == "DISTRESS":
        return "distress"
    elif intent in ["MEDITATION", "MEDITATION_CONTINUE"]:
        return "meditation"
    elif intent == IntentType.LIVE_LOGISTICS.value:
        return "temporal"
    elif intent in [
        "QUERY",
        "FACTUAL",
        "RELATIONAL",
        "FOLLOW_UP",
        "ADVERSARIAL",
        "SAFETY_VIOLATION",
        "GUIDED_TOUR",
        "COMPARATIVE",
    ]:
        if needs_web_search:
            return "temporal"
        if state.get("general_knowledge_mode"):
            return "general"
        return "query"
    elif intent in ["ERROR"]:
        return "casual"
    else:
        return "casual"


def route_after_intent(state: GraphState) -> str:
    """Route after intent classification, checking for web search needs.

    T4-05 (AI-002): DISTRESS routes directly to 'distress' (handle_distress),
    avoiding wasted retrieval, HyDE expansion, and document grading.
    """
    intent = state.get("intent", "CASUAL")
    needs_web_search = state.get("needs_web_search", False)
    if intent == "DISTRESS":
        return "distress"
    elif intent in ["MEDITATION", "MEDITATION_CONTINUE"]:
        return "meditation"
    elif intent == IntentType.LIVE_LOGISTICS.value:
        return "temporal"
    elif intent in [
        "QUERY",
        "FACTUAL",
        "RELATIONAL",
        "FOLLOW_UP",
        "ADVERSARIAL",
        "SAFETY_VIOLATION",
        "GUIDED_TOUR",
        "COMPARATIVE",
    ]:
        if needs_web_search:
            return "temporal"
        if state.get("general_knowledge_mode"):
            return "general"
        return "query"
    elif intent in ["ERROR"]:
        return "casual"
    else:
        return "casual"


if TYPE_CHECKING:
    from langgraph.graph.state import CompiledStateGraph


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Routing helpers (previously in graph.py) — moved here to keep graph wiring
# fully encapsulated inside the strategies.
# ---------------------------------------------------------------------------


def _route_after_reflection(state: GraphState) -> str:
    """Route after self-reflection."""
    if state.get("needs_correction"):
        # Same per-request budget as route_after_grading (Indic requests get a
        # tighter cap); reading the global setting here let Indic loop twice.
        if state.get("rewrite_count", 0) >= max_rewrites_for_state(state):
            # If an answer has already been generated, do not discard it to a bare refusal fallback.
            # Route to verification so LettuceDetect and _redact_unsupported_sentences can
            # redact ungrounded sentences and keep the authentic verified core teaching.
            if state.get("answer"):
                return "verify"
            return "fallback"
        # Opt-in (default off, see app/config.py rag_regenerate_before_rewrite):
        # on the FIRST correction, try a cheap regenerate against the same
        # already-graded context before paying for a full CRAG re-retrieval.
        # Consumes the same rewrite_count budget checked above, so this
        # cannot increase worst-case total attempts.
        if (
            getattr(settings, "rag_regenerate_before_rewrite", False)
            and state.get("rewrite_count", 0) == 0
        ):
            return "regenerate"
        return "rewrite"
    return "verify"


def parallel_start(state: GraphState):
    return [Send("intent_router", state), Send("handle_distress_check", state)]


# B4: abstain causes the bridge can produce (app/answer_contract.py ABSTAIN_CAUSES:
# no_evidence, system_unavailable, topic_boundary, safety). Only "no_evidence" is a soft
# abstain; every other cause is a boundary the bridge already answered, so it ends the graph.
# The brief's cause names (out_of_domain, crisis_redirect, rights_blocked, ...) are not
# emitted anywhere, so an allowlist of the one soft cause is used instead of a denylist:
# an unknown or new cause fails closed (END) rather than open (generating graph).
_SOFT_ABSTAIN_CAUSES: frozenset[str] = frozenset({"no_evidence"})


def _route_after_first_person(state: GraphState):
    """first_person node: END on a serve or a hard abstain, else the general entry.

    - Real serve (``fp_served``) -> END.
    - No ``first_person_result`` -> general entry (the node declined).
    - Soft abstain (``no_evidence``) -> general entry ONLY when generation is allowed
      (``first_person_llm_fallback_enabled``). With the owner's first-person-only posture
      (invariant 21) the static abstain is the answer and the generating graph must not
      improvise a teaching, so it stays END.
    - Any other abstain cause (system_unavailable, topic_boundary, safety, unknown) -> END.

    Fall-through re-runs the normal parallel entry (Send fan-out). Returning END (no
    path_map) stops the graph with the ``first_person_result`` state update, which
    GraphStage extracts as the short-circuit PipelineResult.
    """
    result = state.get("first_person_result")
    if result is None:
        return parallel_start(state)
    metadata = getattr(result, "route_metadata", None) or {}
    if metadata.get("fp_served"):
        return END

    cause = str(metadata.get("abstain_cause", "") or getattr(result, "abstain_reason", "") or "")
    if cause in _SOFT_ABSTAIN_CAUSES:
        from services.fp_fail_closed import teaching_generation_allowed

        if teaching_generation_allowed():
            from app.config import settings

            citations = getattr(result, "citations", None) or []
            if (
                getattr(settings, "first_person_grounded_synthesis_enabled", False)
                and citations
                and "first_person_related_clips" not in state
            ):
                from app.pipeline.stages.first_person_bridge import _eligible_citations

                eligible = _eligible_citations(citations)
                if eligible:
                    state["first_person_related_clips"] = eligible
            return parallel_start(state)
    return END


async def resolve_parallel(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    if state.get("parallel_distress_found", False):
        return {"intent": "DISTRESS", "query_tier": "tier2_simple", "confidence_tier": "high"}
    return {}


def route_after_formatting(state: GraphState) -> str:
    if (
        state.get("route_decision") == "no_context_short_circuit"
        or state.get("route_decision") == "stores_unavailable"
        or (state.get("evaluation_trace") or {}).get("route_decision") == "no_context_short_circuit"
        or state.get("grounding_state") in ("abstained", "system_error")
    ):
        return "end"
    if state.get("_needs_retry", False) and state.get("retry_count", 0) < 2:
        turn_start = float(state.get("start_time") or 0.0)
        elapsed_s = (
            (time.time() - turn_start)
            if turn_start > 1e8
            else ((time.monotonic() - turn_start) if turn_start > 0 else 0.0)
        )
        if turn_start > 0 and elapsed_s >= 6.0:
            logger.info(
                "route_after_formatting: elapsed time (%.2fs) >= 6.0s, skipping retry to enforce sub-10s SLA",
                elapsed_s,
            )
            return "end"
        return "retry_generate"
    return "end"


def _map_docs_to_relevant(state: GraphState) -> dict:
    """Bridge node: maps reranked documents → relevant_docs for fast path.

    Falls back to raw `documents` when reranking produced nothing (e.g. an
    empty candidate set), so a rerank miss degrades to prior behavior instead
    of dropping context entirely. Both branches cap at 5 -- the same
    chunk_limit retrieve_documents already uses for fast/tier2_simple
    (rag/nodes/retrieval.py `chunk_limit = 5`) -- so reranking can reorder
    the candidate set but never widen how many docs reach generate_answer.
    """
    docs = state.get("reranked_docs") or state.get("documents", [])
    return {"relevant_docs": docs[:5]}


class GraphStrategy(abc.ABC):
    """Abstract strategy for building RAG graphs."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Human-readable strategy identifier."""
        ...

    @abc.abstractmethod
    def build(
        self,
        *,
        ollama_service,
        embedding_service,
        qdrant_service,
        lightrag_service,
        serene_mind_engine=None,
    ) -> CompiledStateGraph:
        """Build and return the compiled LangGraph."""
        ...


def route_after_meditation(state) -> str:
    """Send a misrouted doctrinal question into retrieval instead of ending.

    `handle_meditation` already detects when the intent router sent it a
    non-imperative question (step <= 0, no script keyword) and sets
    `_meditation_misroute=True`. Nothing consumed that flag, so the seeker got
    an in-character greeting instead of an answer — observed live 2026-09-12 on
    "What does stillness reveal about our habitual reactions?", which ended in
    383ms having touched no documents. Route it back into the real pipeline.
    """
    return "misroute" if state.get("_meditation_misroute") else "end"


class StandardGraphStrategy(GraphStrategy):
    """Standard graph for most queries (~8 LLM calls)."""

    @property
    def name(self) -> str:
        return "standard"

    def _create_uncompiled_graph(self, **kwargs) -> StateGraph:
        ollama_service = kwargs.get("ollama_service")
        embedding_service = kwargs.get("embedding_service")
        qdrant_service = kwargs.get("qdrant_service")
        lightrag_service = kwargs.get("lightrag_service")
        serene_mind_engine = kwargs.get("serene_mind_engine")

        # ponytail: skip init_services when no services passed — the cached
        # compile path (build_cached) relies on the facade having already
        # called init_services to set module globals. Ceiling: if a caller
        # invokes build() directly with no services AND globals are unset,
        # nodes will fail at invoke; upgrade by requiring services at compile.
        if ollama_service is not None:
            init_services(
                ollama_service,
                embedding_service,
                qdrant_service,
                lightrag_service,
                serene_mind_engine,
                web_search=kwargs.get("web_search"),
                semantic_cache=kwargs.get("semantic_cache"),
                sarvam_cloud=kwargs.get("sarvam_cloud"),
                llm_gateway=kwargs.get("llm_gateway"),
                graphrag_fusion=kwargs.get("graphrag_fusion"),
            )

        graph = StateGraph(GraphState)

        # --- Add all nodes ---
        graph.add_node("intent_router", intent_router)
        graph.add_node("handle_distress_check", handle_distress_check)
        graph.add_node("resolve_parallel", resolve_parallel)
        graph.add_node("resolve_followup", resolve_followup)
        graph.add_node("navigate_and_hyde", navigate_and_hyde)
        graph.add_node("retrieve_documents", retrieve_documents)
        graph.add_node("agentic_graph_traversal", agentic_graph_traversal)
        graph.add_node("rerank_documents", rerank_documents)
        graph.add_node("grade_documents", grade_documents)
        graph.add_node("enrich_context", enrich_context)
        graph.add_node("rewrite_query", rewrite_query)
        graph.add_node("regenerate_gate", regenerate_gate)
        graph.add_node("generate_answer", generate_answer)
        graph.add_node("reflect_on_answer", reflect_on_answer)
        graph.add_node("verify_answer", combined_grade_and_verify)
        graph.add_node("extract_citations", extract_citations)
        graph.add_node("context_engineer", context_engineer)
        graph.add_node("format_final_answer", format_final_answer)
        graph.add_node("handle_casual", handle_casual)
        graph.add_node("handle_distress", handle_distress)
        graph.add_node("handle_meditation", handle_meditation)
        graph.add_node("handle_fallback", handle_fallback)
        graph.add_node("web_search", web_search_node)
        graph.add_node("cross_teacher_reasoning", cross_teacher_reasoning)

        # --- Pipeline-module entry (plug-and-play registry) ---
        # Static topology, dynamic routing (LangGraph guidance): the router
        # picks the first enabled+claiming PipelineModule per request
        # (rag/pipeline_registry.py) and falls back to the parallel general
        # entry. "first_person" exists in the topology at all times but is
        # only ever entered when its live kill-switch is on; with it off the
        # routing is exactly the old START -> parallel_start wiring.
        graph.add_node("first_person", first_person_node)
        graph.add_conditional_edges(
            START,
            make_entry_router(parallel_start),
            ["first_person", "intent_router", "handle_distress_check"],
        )
        graph.add_conditional_edges("first_person", _route_after_first_person)
        graph.add_edge("intent_router", "resolve_parallel")
        graph.add_edge("handle_distress_check", "resolve_parallel")

        # --- Conditional edges from merge point ---
        graph.add_conditional_edges(
            "resolve_parallel",
            route_after_intent,
            {
                "distress": "handle_distress",
                "meditation": "handle_meditation",
                "casual": "handle_casual",
                "temporal": "web_search",
                "general": "retrieve_documents",
                "query": "resolve_followup",
            },
        )

        graph.add_edge("web_search", "resolve_followup")

        def _route_after_followup(state: GraphState) -> str:
            # General mode has already resolved conversational references and
            # does not need the doctrine expansion/HYDE planning round trips.
            return (
                "retrieve_documents" if state.get("general_knowledge_mode") else "navigate_and_hyde"
            )

        graph.add_conditional_edges(
            "resolve_followup",
            _route_after_followup,
            {
                "retrieve_documents": "retrieve_documents",
                "navigate_and_hyde": "navigate_and_hyde",
            },
        )
        # B22 latency fix (2026-09-12): decompose_query, navigate_knowledge_tree,
        # and generate_hyde all read only state["question"]/["rewritten_query"]
        # and the query tier -- none reads another's output -- but were
        # previously wired as a sequential decompose_query -> navigate_and_hyde
        # edge pair, paying for two independent LLM round trips back-to-back.
        # A true LangGraph fan-out/join for these nodes caused an OR-join race
        # (both nodes failing or executing out of sync degraded retrieval), so
        # decompose_query now runs inside navigate_and_hyde's asyncio.gather
        # instead of being its own graph node -- see rag/nodes/retrieval.py.
        graph.add_edge("navigate_and_hyde", "retrieve_documents")

        # Agentic graph traversal is unreviewed for default hot paths; only invoked
        # when intent is COMPARATIVE and feature flag is explicitly enabled.
        def _route_after_retrieve(state: GraphState) -> str:
            # General questions do not need doctrine-specific reranking, grading,
            # or rewrite loops after the domain router deliberately skipped that
            # corpus. Route straight to shared context assembly and generation.
            if state.get("general_knowledge_mode"):
                return "context_engineer"
            if state.get("intent") == "COMPARATIVE" and getattr(
                settings, "agentic_graph_traversal_enabled", False
            ):
                return "agentic_graph_traversal"
            return "rerank_documents"

        graph.add_conditional_edges(
            "retrieve_documents",
            _route_after_retrieve,
            {
                "agentic_graph_traversal": "agentic_graph_traversal",
                "rerank_documents": "rerank_documents",
                "context_engineer": "context_engineer",
            },
        )
        graph.add_edge("agentic_graph_traversal", "rerank_documents")
        graph.add_edge("rerank_documents", "grade_documents")
        graph.add_edge("grade_documents", "cross_teacher_reasoning")

        graph.add_conditional_edges(
            "cross_teacher_reasoning",
            route_after_grading,
            {
                "relevant": "enrich_context",
                "distress": "handle_distress",
                "rewrite": "rewrite_query",
                "fallback": "handle_fallback",
            },
        )

        graph.add_edge("enrich_context", "context_engineer")
        graph.add_edge("context_engineer", "generate_answer")

        graph.add_edge("rewrite_query", "retrieve_documents")
        graph.add_edge("regenerate_gate", "generate_answer")

        graph.add_edge("generate_answer", "reflect_on_answer")
        graph.add_conditional_edges(
            "reflect_on_answer",
            _route_after_reflection,
            {
                "rewrite": "rewrite_query",
                "regenerate": "regenerate_gate",
                "fallback": "handle_fallback",
                "verify": "verify_answer",
            },
        )
        graph.add_edge("verify_answer", "extract_citations")
        graph.add_edge("extract_citations", "format_final_answer")

        # --- Reject-and-retry loop ---
        graph.add_conditional_edges(
            "format_final_answer",
            route_after_formatting,
            {"retry_generate": "generate_answer", "end": END},
        )

        # --- Terminal edges ---
        graph.add_edge("handle_casual", END)
        graph.add_edge("handle_distress", END)
        graph.add_conditional_edges(
            "handle_meditation",
            route_after_meditation,
            {"misroute": "resolve_followup", "end": END},
        )
        graph.add_edge("handle_fallback", END)

        return graph

    def build(self, **kwargs) -> CompiledStateGraph:
        graph = self._create_uncompiled_graph(**kwargs)
        compiled = graph.compile()
        logger.info("LangGraph STANDARD pipeline compiled successfully")
        return compiled


class FastGraphStrategy(GraphStrategy):
    """Minimal graph for simple queries (~3 LLM calls)."""

    @property
    def name(self) -> str:
        return "fast"

    def build(self, **kwargs) -> CompiledStateGraph:
        ollama_service = kwargs.get("ollama_service")
        embedding_service = kwargs.get("embedding_service")
        qdrant_service = kwargs.get("qdrant_service")
        lightrag_service = kwargs.get("lightrag_service")
        serene_mind_engine = kwargs.get("serene_mind_engine")

        # ponytail: skip init_services when no services passed — the cached
        # compile path (build_cached) relies on the facade having already
        # called init_services to set module globals. Ceiling: if a caller
        # invokes build() directly with no services AND globals are unset,
        # nodes will fail at invoke; upgrade by requiring services at compile.
        if ollama_service is not None:
            init_services(
                ollama_service,
                embedding_service,
                qdrant_service,
                lightrag_service,
                serene_mind_engine,
                web_search=kwargs.get("web_search"),
                semantic_cache=kwargs.get("semantic_cache"),
                sarvam_cloud=kwargs.get("sarvam_cloud"),
                llm_gateway=kwargs.get("llm_gateway"),
                graphrag_fusion=kwargs.get("graphrag_fusion"),
            )

        graph = StateGraph(GraphState)

        # Core fast-path nodes (resolve_followup removed for speed). The
        # retrieval shortcut remains, but verification is always present.
        graph.add_node("intent_router", intent_router)
        graph.add_node("handle_distress_check", handle_distress_check)
        graph.add_node("resolve_parallel", resolve_parallel)
        graph.add_node("retrieve_documents", retrieve_documents)
        # Reranking on the Fast lane (2026-09-22): retrieve_documents caps the
        # candidate set at ~5-7 docs for fast/tier2_simple (see
        # rag/nodes/retrieval.py chunk_limit), so the cross-encoder pass here
        # is cheap. rerank_documents also self-protects latency: its
        # high-confidence bypass path (off in production) skips the cross-encoder
        # entirely when the top retrieval score already clears
        # rerank_bypass_threshold (0.85) for fast/tier2_simple tiers -- the
        # RETRIEVAL_QUALITY.md §5.4 "pre-filter before the expensive
        # cross-encoder" pattern is already built into the node.
        graph.add_node("rerank_documents", rerank_documents)
        graph.add_node("_map_docs_to_relevant", _map_docs_to_relevant)
        graph.add_node("generate_answer", generate_answer)
        graph.add_node("reflect_on_answer", reflect_on_answer)
        graph.add_node("verify_answer", combined_grade_and_verify)
        graph.add_node("extract_citations", extract_citations)
        graph.add_node("format_final_answer", format_final_answer)

        # Terminal handlers
        graph.add_node("handle_casual", handle_casual)
        graph.add_node("handle_distress", handle_distress)
        graph.add_node("handle_meditation", handle_meditation)
        graph.add_node("handle_fallback", handle_fallback)
        graph.add_node("web_search", web_search_node)

        # --- Pipeline-module entry (plug-and-play registry) ---
        # Static topology, dynamic routing (LangGraph guidance): the router
        # picks the first enabled+claiming PipelineModule per request
        # (rag/pipeline_registry.py) and falls back to the parallel general
        # entry. "first_person" exists in the topology at all times but is
        # only ever entered when its live kill-switch is on; with it off the
        # routing is exactly the old START -> parallel_start wiring.
        graph.add_node("first_person", first_person_node)
        graph.add_conditional_edges(
            START,
            make_entry_router(parallel_start),
            ["first_person", "intent_router", "handle_distress_check"],
        )
        graph.add_conditional_edges("first_person", _route_after_first_person)
        graph.add_edge("intent_router", "resolve_parallel")
        graph.add_edge("handle_distress_check", "resolve_parallel")

        graph.add_conditional_edges(
            "resolve_parallel",
            route_after_intent_fast,
            {
                "distress": "handle_distress",
                "meditation": "handle_meditation",
                "casual": "handle_casual",
                "temporal": "web_search",
                # Resolve follow-up skipped for fast graph to reduce latency
                "general": "retrieve_documents",
                "query": "retrieve_documents",
            },
        )

        graph.add_edge("web_search", "retrieve_documents")

        def _route_after_fast_retrieve(state: GraphState) -> str:
            # General turns should reach generation directly: there are no
            # doctrine docs to rerank or grade, and those stages otherwise
            # funnel an ordinary knowledge question into the doctrine fallback.
            return (
                "_map_docs_to_relevant"
                if state.get("general_knowledge_mode")
                else "rerank_documents"
            )

        graph.add_conditional_edges(
            "retrieve_documents",
            _route_after_fast_retrieve,
            {
                "rerank_documents": "rerank_documents",
                "_map_docs_to_relevant": "_map_docs_to_relevant",
            },
        )
        graph.add_edge("rerank_documents", "_map_docs_to_relevant")
        graph.add_edge("_map_docs_to_relevant", "generate_answer")
        graph.add_edge("generate_answer", "reflect_on_answer")
        graph.add_edge("reflect_on_answer", "verify_answer")
        graph.add_edge("verify_answer", "extract_citations")
        graph.add_edge("extract_citations", "format_final_answer")

        # --- Reject-and-retry loop ---
        graph.add_conditional_edges(
            "format_final_answer",
            route_after_formatting,
            {"retry_generate": "generate_answer", "end": END},
        )

        graph.add_edge("handle_casual", END)
        graph.add_edge("handle_distress", END)
        graph.add_conditional_edges(
            "handle_meditation",
            route_after_meditation,
            {"misroute": "retrieve_documents", "end": END},
        )
        graph.add_edge("handle_fallback", END)

        compiled = graph.compile()
        logger.info("LangGraph FAST pipeline compiled successfully")
        return compiled


async def deep_contradiction_gate(state: GraphState) -> dict:
    """Extra verification pass for tier4_deep queries before final formatting.

    Runs a second verification pass via the LLM gateway when available, and
    otherwise falls back to a lightweight LettuceDetect re-check. Emits the
    same `needs_correction` / `reflection_feedback` keys that the existing
    reflection loop already consumes, so no new routing vocabulary is needed.
    """
    query_tier = state.get("query_tier", "standard")
    if query_tier != "tier4_deep":
        return {"needs_correction": False}

    answer = state.get("answer", "")
    relevant_docs = state.get("relevant_docs", [])
    context = "\n\n".join(
        d.get("text") or d.get("content", "") for d in relevant_docs if isinstance(d, dict)
    )

    if not answer or not context or len(context.strip()) < 200:
        logger.warning("deep_contradiction_gate: insufficient answer/context for deep verification")
        return {
            "needs_correction": True,
            "reflection_feedback": "Deep verification skipped: insufficient context",
        }

    # Standard verification already performed a strict faithfulness check.
    # Reusing it is safe only for an explicit pass above the configured floor;
    # all uncertain, partial, failed, or missing results still take the full
    # deep contradiction path below. This removes a redundant provider round
    # trip on high-confidence answers without weakening abstention semantics.
    standard_verification = state.get("verification")
    faithfulness_score = state.get("faithfulness_score")
    try:
        strict_pass = (
            isinstance(standard_verification, dict)
            and standard_verification.get("passed") is True
            and state.get("is_faithful") is True
            and float(faithfulness_score) >= float(settings.faithfulness_floor)
        )
    except (TypeError, ValueError):
        strict_pass = False
    if strict_pass:
        logger.info(
            "deep_contradiction_gate: reusing strict standard verification (score=%.3f)",
            float(faithfulness_score),
        )
        return {
            "needs_correction": False,
            "reflection_feedback": "Deep verification reused strict standard verification",
        }

    from rag.nodes import _services

    gateway = _services._llm_gateway
    if gateway is not None:
        try:
            cove_result = await asyncio.wait_for(
                gateway.verify_answer(answer=answer, context=context),
                timeout=float(getattr(settings, "cove_verification_timeout", 12.0)),
            )
            is_faithful = bool(cove_result.get("is_faithful", cove_result.get("passed", False)))
            if not is_faithful:
                # Verifier detail text is provider-generated and untrusted.
                # Do not feed arbitrary detail strings back into the reflection prompt.
                return {
                    "needs_correction": True,
                    "reflection_feedback": "Deep contradiction gate rejected the draft as unfaithful",
                }
            return {"needs_correction": False}
        except Exception as exc:
            logger.warning(
                "deep_contradiction_gate: gateway verify failed (%s); falling back to LettuceDetect",
                type(exc).__name__,
            )

    lettuce_detect = _services._lettuce_detect
    if lettuce_detect is None:
        logger.warning(
            "deep_contradiction_gate: no verification service available, marking as needing correction"
        )
        return {"needs_correction": True, "reflection_feedback": "Deep verification unavailable"}

    try:
        # Dedicated executor, not asyncio.to_thread()'s shared default pool --
        # see LettuceDetectService._shared_executor's comment.
        result = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                LettuceDetectService._shared_executor,
                lambda: lettuce_detect.score_faithfulness(
                    state.get("question", ""), context, answer
                ),
            ),
            timeout=float(getattr(settings, "faithfulness_verification_timeout", 8.0)),
        )
        is_faithful = result.get("is_faithful", False)
        score = result.get("score", 0.0)
        if score < settings.faithfulness_floor:
            is_faithful = False
        if not is_faithful:
            return {
                "needs_correction": True,
                "reflection_feedback": f"Deep contradiction gate (LettuceDetect) failed: score={score:.2f}",
            }
        return {"needs_correction": False}
    except TimeoutError:
        logger.warning("deep_contradiction_gate: faithfulness scorer deadline exceeded")
        return {
            "needs_correction": True,
            "reflection_feedback": "Deep verification deadline exceeded; answer remains unverified",
        }
    except Exception as exc:
        logger.error(
            "deep_contradiction_gate: LettuceDetect fallback failed (%s)",
            type(exc).__name__,
        )
        return {
            "needs_correction": True,
            "reflection_feedback": "Deep verification failed; the draft remains unverified",
        }


class DeepGraphStrategy(GraphStrategy):
    """Deep graph — extends standard wiring with extra verification/research edges.

    Builds on the standard strategy and adds a contradiction/ontology gate for
    tier4_deep queries (an extra verification pass after the standard verify node
    and before citations/formatting). Keeps the same entry/exit contract as the
    other strategies.
    """

    @property
    def name(self) -> str:
        return "deep"

    def build(self, **kwargs) -> CompiledStateGraph:
        # Ponytail: extend standard wiring with one extra node + conditional edge.
        standard = StandardGraphStrategy()
        builder = standard._create_uncompiled_graph(**kwargs)
        builder.add_node("deep_contradiction_gate", deep_contradiction_gate)

        def _route_after_verify(state: GraphState) -> str:
            return "deep" if state.get("query_tier") == "tier4_deep" else "extract"

        def _route_deep_gate(state: GraphState) -> str:
            """Route back into the reflection/rewrite loop when the deep gate
            finds a contradiction; otherwise continue to citation extraction."""
            if state.get("needs_correction", False):
                return "reflect"
            return "extract"

        # Replace the existing verify_answer -> extract_citations edge with a
        # conditional edge that runs the deep gate for tier4_deep queries.
        builder.edges.discard(("verify_answer", "extract_citations"))
        builder.add_conditional_edges(
            "verify_answer",
            _route_after_verify,
            {
                "deep": "deep_contradiction_gate",
                "extract": "extract_citations",
            },
        )
        builder.add_conditional_edges(
            "deep_contradiction_gate",
            _route_deep_gate,
            {
                "reflect": "reflect_on_answer",
                "extract": "extract_citations",
            },
        )
        compiled = builder.compile()
        logger.info("LangGraph DEEP pipeline compiled successfully")
        return compiled


# ---------------------------------------------------------------------------
# Compile cache
# ---------------------------------------------------------------------------
# ponytail: one lru_cache, no new class. Graph wiring is static (node
# function references + edges); services are NOT baked into the compiled
# graph — nodes read module globals set by init_services at invoke time.
# So caching the compiled graph by strategy name alone is safe. The facade
# (graph.py) calls init_services with the caller's services BEFORE
# build_cached, so the globals are set before any invoke. Ceiling: maxsize=4
# covers the 3 strategies + headroom; if a strategy variant is added beyond
# that, raise maxsize. LangGraph compiled graphs are thread-safe for invoke.

_STRATEGY_FACTORIES = {
    "standard": StandardGraphStrategy,
    "fast": FastGraphStrategy,
    "deep": DeepGraphStrategy,
}


@lru_cache(maxsize=4)
def build_cached(strategy_name: str) -> CompiledStateGraph:
    """Compile a strategy ONCE and return the cached CompiledStateGraph.

    Caller must have called ``init_services`` with valid services beforehand
    (the facade in ``rag.graph`` does this). Repeated calls return the same
    compiled graph instance, avoiding the 50-200ms per-call compile cost.
    """
    try:
        factory = _STRATEGY_FACTORIES[strategy_name]
    except KeyError as exc:
        raise ValueError(f"build_cached: unknown strategy {strategy_name!r}") from exc
    # No service kwargs: build() skips init_services (globals already set by
    # the facade) and only assembles the static graph wiring.
    return factory().build()


def clear_graph_cache() -> None:
    """Reset the compile cache (tests / container rebuild)."""
    build_cached.cache_clear()
