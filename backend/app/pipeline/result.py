"""Pipeline result types for Mukthi Guru orchestration.

These dataclasses are intentionally immutable (frozen) to prevent
accidental mutation during the pipeline flow.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AnswerEvidence:
    """Structured provenance for evidence actually available to an answer."""

    corpus_id: str
    release_version: int | None
    model_policy_id: str
    evidence_support_label: str
    source_count: int
    top_source_score: float | None
    citations_verified: bool | None = None


@dataclass(frozen=True)
class PersonalizationProvenance:
    """Safe, user-facing explanation of personal context used for one answer."""

    used: bool
    profile_preferences: bool = False
    personal_memory: bool = False
    private_graph_links: int = 0


@dataclass(frozen=True)
class TeachingAttribution:
    """Safe, UI-ready attribution that never represents the assistant as a teacher."""

    label: str
    source_backed: bool
    teacher_name: str | None = None


@dataclass(frozen=True)
class ActionStep:
    """A bounded, optional next step derived from structured pipeline output."""

    title: str
    instruction: str
    optional: bool = True
    safety_note: str | None = None


@dataclass(frozen=True)
class GuidancePlan:
    """Structured presentation guidance; it is never inferred from generated prose."""

    response_mode: str
    language: str
    attribution: TeachingAttribution
    action_step: ActionStep | None = None
    reflection_prompt: str | None = None


_NON_GENERATED_ROUTES = frozenset(
    {
        "off_topic_domain_boundary",
        "live_info_unavailable",
        "crisis_redirect",
        "guardrail",
        "casual",
        "first_person_bridge",
        "first_person_abstain",
        "off_topic",
        "blocked",
    }
)


@dataclass(frozen=True)
class PipelineResult:
    """Result of a full pipeline execution.

    Attributes
    ----------
    final_answer: str
        The response text (already translated if needed).
    intent: str
        Detected intent (QUERY, CASUAL, MEDITATION, DISTRESS, ERROR).
    meditation_step: int
        Current meditation step if applicable.
    citations: list
        List of citation dicts with source_url, score, etc.
    trace_id: str
        Unique query identifier.
    latency_ms: int
        Total end-to-end latency in milliseconds.
    model_used: str | None
        Name of the LLM model that generated the response.
    model_provider: str | None
        Provider name (sarvam_cloud, ollama, etc.).
    route_decision: str
        Routing decision (semantic_cache, fast, standard, deep, error).
    query_tier: str | None
        Graph tier selected (fast, standard, deep).
    blocked: bool
        Whether the response was blocked by guardrails.
    block_reason: str | None
        Reason for blocking, if applicable.
    cache_hit: bool
        Whether the response came from cache.
    proactive_serene_mind: dict | None
        Proactive Serene Mind trigger data, if any.
    faithfulness_score: float | None
        LettuceDetect / Self-RAG faithfulness score. None means verification
        never ran (not computed) -- distinct from a real measured 0.0 failure.
    hallucination_flag: bool
        Whether the answer was flagged as potentially hallucinated.
    retrieval_metadata: dict | None
        Metadata about retrieved chunks (chunk_ids, scores, top_k).
    trigger_events: list[dict]
        List of trigger events (e.g., DISTRESS).
    safety_events: list[dict]
        List of safety events (guardrail blocks).
    spans: list[dict]
        Per-node timing spans from LangGraph.
    node_timings: dict
        Per-node execution timings in milliseconds from GraphState.
    follow_up_suggestions: list[str]
        Suggested follow-up questions.
    """

    final_answer: str = ""
    intent: str = "CASUAL"
    meditation_step: int = 0
    citations: list = field(default_factory=list)
    trace_id: str = ""
    latency_ms: int = 0
    model_used: str | None = None
    model_provider: str | None = None
    route_decision: str = ""
    query_tier: str | None = None
    blocked: bool = False
    block_reason: str | None = None
    cache_hit: bool = False
    proactive_serene_mind: dict | None = None
    # None = never measured. These used to default to 1.0, so every result
    # built without a verifier (distress, guardrail blocks, cache hits, kill
    # switch, first-person, coalesced) reached telemetry as a PERFECT score.
    # Relevancy/precision/recall are not computed at serve time at all.
    faithfulness_score: float | None = None
    hallucination_flag: bool = False
    verification: dict | None = None
    answer_relevancy: float | None = None
    context_precision: float | None = None
    context_recall: float | None = None
    confidence_score: float | None = None
    judge_reasoning: str = ""
    citations_verified: bool | None = None
    orphan_citations_stripped: bool | None = None
    evaluation_trace: dict | None = None
    retrieval_metadata: dict | None = None
    trigger_events: list[dict] = field(default_factory=list)
    safety_events: list[dict] = field(default_factory=list)
    spans: list[dict] = field(default_factory=list)
    node_timings: dict = field(default_factory=dict)
    follow_up_suggestions: list[str] = field(default_factory=list)
    audio_url: str | None = None
    kg_concept_nodes: list[str] = field(default_factory=list)
    daily_practice_card: dict | None = None
    live_logistics_events: list[dict] = field(default_factory=list)
    # Populated only from structured retrieval/release/policy facts.
    answer_evidence: AnswerEvidence | None = None
    personalization_provenance: PersonalizationProvenance | None = None
    # Populated only from structured practice, language, and citation fields.
    guidance_plan: GuidancePlan | None = None
    # Release provenance and model policy manifest
    release_manifest: dict | None = None
    # Retrieval evidence bands produced after all vector/graph channels finalize.
    provenance_context: dict | None = None
    # Internal-only route facts. Deliberately omitted from to_chat_response().
    route_metadata: dict = field(default_factory=dict)
    # Internal-only accumulated token/cost telemetry for trace attribution.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_estimate: float | None = None
    telemetry_model: str | None = None
    telemetry_provider: str | None = None

    def __post_init__(self) -> None:
        """F-VERIFY-1 guard: hallucination_flag=True can never coexist with a
        citations_verified=True claim, in either the top-level field or the
        `verification` dict — no consumer could trust either field if both
        were allowed to be True on the same result. Enforced once, here, so
        no call site (present or future) can reconstruct the bad state.

        COERCES rather than raises (changed 2026-09-17). The invariant's
        purpose is that no consumer ever sees both True; forcing
        citations_verified to False satisfies that purpose exactly, and in the
        only safe direction — an answer flagged as hallucinating is never
        marked verified. Raising did something strictly worse: it destroyed a
        finished answer over a *metadata* inconsistency. Measured live
        2026-09-17 on a golden_qa_bank run, 12% of questions (1/8) were lost
        this way — 48-69 seconds of retrieval, generation and verification
        discarded at the assembly boundary, and the seeker shown "The Guru
        encountered an error. Please try again." The trigger was an ONNX
        reranker OOM degrading verification to faithfulness_score=0.0 while
        `citations_verified` still carried its old default of True (now fixed
        at source in rag/nodes/generation.py).

        A metadata contradiction is a reason to distrust the metadata, not a
        reason to throw away the answer. It is logged at ERROR and recorded in
        route_metadata so it stays visible rather than becoming silent."""
        # `object.__setattr__` because this dataclass is frozen -- coercion is
        # the one place a field is rewritten after construction, deliberately.
        contradiction = ""
        if self.hallucination_flag and self.citations_verified is True:
            contradiction = (
                "citations_verified=True is incompatible with hallucination_flag=True "
                f"(faithfulness_score={self.faithfulness_score!r})"
            )
            object.__setattr__(self, "citations_verified", False)
        if (
            self.hallucination_flag
            and isinstance(self.verification, dict)
            and self.verification.get("citations_verified") is True
        ):
            contradiction += (
                " verification['citations_verified']=True is incompatible "
                "with hallucination_flag=True"
            )
            object.__setattr__(
                self, "verification", {**self.verification, "citations_verified": False}
            )

        if not self.citations:
            if self.citations_verified is True:
                contradiction += " citations_verified=True is incompatible with empty citations"
                object.__setattr__(self, "citations_verified", False)
            if (
                isinstance(self.verification, dict)
                and self.verification.get("citations_verified") is True
            ):
                contradiction += (
                    " verification['citations_verified']=True is incompatible with empty citations"
                )
                object.__setattr__(
                    self, "verification", {**self.verification, "citations_verified": False}
                )

        if contradiction:
            logger.error(
                "F-VERIFY-1: coerced citations_verified to False -- %s", contradiction.strip()
            )
            object.__setattr__(
                self,
                "route_metadata",
                {
                    **(self.route_metadata or {}),
                    "verify_invariant_coerced": contradiction.strip(),
                },
            )

    def with_latency(self, latency_ms: int) -> PipelineResult:
        """Return a new PipelineResult with updated latency."""
        return PipelineResult(
            final_answer=self.final_answer,
            intent=self.intent,
            meditation_step=self.meditation_step,
            citations=self.citations,
            trace_id=self.trace_id,
            latency_ms=latency_ms,
            model_used=self.model_used,
            model_provider=self.model_provider,
            route_decision=self.route_decision,
            query_tier=self.query_tier,
            blocked=self.blocked,
            block_reason=self.block_reason,
            cache_hit=self.cache_hit,
            proactive_serene_mind=self.proactive_serene_mind,
            faithfulness_score=self.faithfulness_score,
            hallucination_flag=self.hallucination_flag,
            answer_relevancy=self.answer_relevancy,
            context_precision=self.context_precision,
            context_recall=self.context_recall,
            confidence_score=self.confidence_score,
            judge_reasoning=self.judge_reasoning,
            citations_verified=self.citations_verified,
            orphan_citations_stripped=self.orphan_citations_stripped,
            evaluation_trace=self.evaluation_trace,
            retrieval_metadata=self.retrieval_metadata,
            trigger_events=self.trigger_events,
            safety_events=self.safety_events,
            spans=self.spans,
            node_timings=self.node_timings,
            follow_up_suggestions=self.follow_up_suggestions,
            audio_url=self.audio_url,
            kg_concept_nodes=self.kg_concept_nodes,
            daily_practice_card=self.daily_practice_card,
            live_logistics_events=self.live_logistics_events,
            answer_evidence=self.answer_evidence,
            personalization_provenance=self.personalization_provenance,
            guidance_plan=self.guidance_plan,
            verification=self.verification,
            release_manifest=self.release_manifest,
            provenance_context=self.provenance_context,
            route_metadata=self.route_metadata,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            cost_estimate=self.cost_estimate,
            telemetry_model=self.telemetry_model,
            telemetry_provider=self.telemetry_provider,
        )

    def with_token_usage(
        self,
        *,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        cost_estimate: float | None,
        model_used: str | None = None,
        model_provider: str | None = None,
    ) -> PipelineResult:
        """Return a new PipelineResult with attached token/cost telemetry.

        Static refusals and verbatim-clip routes intentionally leave public
        ``model_used`` as ``None`` (no LLM authored the response); auxiliary
        classifier/judge models still ride on internal ``telemetry_model`` for
        cost/token attribution without claiming answer generation.
        """
        expose_model = self.route_decision not in _NON_GENERATED_ROUTES
        return PipelineResult(
            final_answer=self.final_answer,
            intent=self.intent,
            meditation_step=self.meditation_step,
            citations=self.citations,
            trace_id=self.trace_id,
            latency_ms=self.latency_ms,
            model_used=(model_used or self.model_used) if expose_model else self.model_used,
            model_provider=(
                (model_provider or self.model_provider) if expose_model else self.model_provider
            ),
            route_decision=self.route_decision,
            query_tier=self.query_tier,
            blocked=self.blocked,
            block_reason=self.block_reason,
            cache_hit=self.cache_hit,
            proactive_serene_mind=self.proactive_serene_mind,
            faithfulness_score=self.faithfulness_score,
            hallucination_flag=self.hallucination_flag,
            answer_relevancy=self.answer_relevancy,
            context_precision=self.context_precision,
            context_recall=self.context_recall,
            confidence_score=self.confidence_score,
            judge_reasoning=self.judge_reasoning,
            citations_verified=self.citations_verified,
            orphan_citations_stripped=self.orphan_citations_stripped,
            evaluation_trace=self.evaluation_trace,
            retrieval_metadata=self.retrieval_metadata,
            trigger_events=self.trigger_events,
            safety_events=self.safety_events,
            spans=self.spans,
            node_timings=self.node_timings,
            follow_up_suggestions=self.follow_up_suggestions,
            audio_url=self.audio_url,
            kg_concept_nodes=self.kg_concept_nodes,
            daily_practice_card=self.daily_practice_card,
            live_logistics_events=self.live_logistics_events,
            answer_evidence=self.answer_evidence,
            personalization_provenance=self.personalization_provenance,
            guidance_plan=self.guidance_plan,
            verification=self.verification,
            release_manifest=self.release_manifest,
            provenance_context=self.provenance_context,
            route_metadata=self.route_metadata,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_estimate=cost_estimate,
            telemetry_model=model_used or self.model_used or self.telemetry_model,
            telemetry_provider=model_provider or self.model_provider or self.telemetry_provider,
        )

    def to_chat_response(self) -> dict[str, Any]:
        """Convert to a dict compatible with ChatResponse schema."""
        return {
            "response": self.final_answer,
            "intent": self.intent,
            "meditation_step": self.meditation_step,
            "citations": self.citations,
            "blocked": self.blocked,
            "block_reason": self.block_reason,
            "trace_id": self.trace_id,
            "latency_ms": self.latency_ms,
            "model_used": self.model_used,
            "model_provider": self.model_provider,
            "route_decision": self.route_decision,
            "query_tier": self.query_tier,
            "cache_hit": self.cache_hit,
            # Retrieval provenance. This serializer feeds the LIVE /api/chat
            # path (ChatResponse(**job["result"]) in app/api/chat.py); the
            # builder in chat_v2_endpoint is the A/B ChatEngine surface and
            # fixing only that one leaves production unchanged — the same trap
            # that put a 2026-09-12 latency fix in the wrong LLM provider.
            "evaluation_trace": self.evaluation_trace,
            "retrieval_metadata": self.retrieval_metadata,
            "proactive_serene_mind": self.proactive_serene_mind,
            "faithfulness_score": self.faithfulness_score,
            "hallucination_flag": self.hallucination_flag,
            "node_timings": self.node_timings,
            "follow_up_suggestions": self.follow_up_suggestions,
            "citations_verified": self.citations_verified,
            "orphan_citations_stripped": self.orphan_citations_stripped,
            "live_logistics_events": self.live_logistics_events,
            "verification": self.verification,
            "answer_evidence": (
                None if self.answer_evidence is None else asdict(self.answer_evidence)
            ),
            "personalization_provenance": (
                None
                if self.personalization_provenance is None
                else asdict(self.personalization_provenance)
            ),
            "guidance_plan": (None if self.guidance_plan is None else asdict(self.guidance_plan)),
            "release_manifest": self.release_manifest,
            "provenance_context": self.provenance_context,
            # Invariant 1: platform copy that accompanies a served clip (distress
            # compassion framing, relationship/addiction safety boundaries, the
            # human support line). It is rendered as its own block by the client so
            # the answer body stays pure evidence. Empty list = nothing extra.
            "safety_notices": list((self.route_metadata or {}).get("safety_notices") or []),
            "related_clips": list((self.route_metadata or {}).get("related_clips") or []),
        }
