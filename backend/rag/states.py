"""
Mukthi Guru — LangGraph State Definition

Design Patterns:
  - State Machine: TypedDict defines the complete state shape
  - Immutable by Convention: State is passed between nodes, each node returns
    a partial update dict that LangGraph merges

This state flows through all 11 layers of the anti-hallucination pipeline.
Every node reads what it needs and writes what it produces.
"""

from typing import Annotated, Any, Optional

from typing_extensions import TypedDict


def add_dicts(left: dict, right: dict) -> dict:
    if not left:
        return right
    if not right:
        return left
    return {**left, **right}


def collect_sub_results(existing: list, new: list) -> list:
    """
    Fan-in reducer for LangGraph Send API parallel sub-query branches.

    Each Send branch returns {"sub_results": [doc, doc, ...]}.  This reducer
    collects each branch's list as a separate element so merge_sub_results can
    apply RRF across sub-queries independently::

        existing=[]           new=[doc1, doc2]  →  [[doc1, doc2]]
        existing=[[d1,d2]]    new=[doc3]        →  [[d1,d2],[doc3]]
    """
    return existing + [new]


def take_max(left: int, right: int) -> int:
    """Reducer for monotone counters written by concurrent branches (e.g. CRAG
    rewrite rounds): both branches increment from the same base, so max keeps
    the true round count instead of raising InvalidUpdateError."""
    return max(left or 0, right or 0)


def keep_latest(left, right):
    """Reducer for single-value channels that concurrent branches may both set;
    the newest write wins. Only None counts as "no value" — False/0/[]/"" are
    legitimate writes (e.g. needs_correction=False must clear a stale True)."""
    return left if right is None else right


class GraphState(TypedDict):
    """
    Complete state for the Mukthi Guru RAG pipeline.

    Each field documents which node reads/writes it:

    Input Fields (set by the API handler):
      - question:     Original user question
      - chat_history: Previous messages for context

    Routing Fields:
      - intent:       Set by intent_router. DISTRESS | QUERY | CASUAL

    Retrieval Fields:
      - documents:    Set by retrieve_documents. List of retrieved doc dicts
      - reranked_docs: Set by rerank_documents. Top-k after CrossEncoder

    CRAG Fields:
      - relevant_docs: Set by grade_documents. Docs that passed relevance check
      - rewrite_count: Tracks CRAG rewrite iterations (max 3)
      - rewritten_query: The most recent rewritten query

    Decomposition Fields:
      - sub_queries:    Set by decompose_query. Atomic sub-questions
      - is_complex:     Whether query needs decomposition

    Stimulus RAG Fields:
      - hints:          Set by extract_hints. Key evidence phrases

    Generation Fields:
      - answer:         Set by generate_answer. The LLM's response
      - citations:      Source URLs cited in the answer

    Self-RAG Fields:
      - is_faithful:    Set by check_faithfulness. Boolean grounding check

    CoVe Fields:
      - verification:   Set by verify_answer. Verification result dict

    Guardrail Fields:
      - input_blocked:  Set by NeMo input rail. Was input harmful?
      - output_blocked: Set by NeMo output rail. Was output harmful?
      - block_reason:   Why the message was blocked

    Meditation Fields:
      - meditation_step: Current step in Serene Mind flow (0-4)
      - meditation_response: The meditation guidance text

    Final Fields:
      - final_answer:   The response sent to the user
      - error:          Error message if pipeline failed
    """

    # Input
    question: str
    chat_history: list[dict]

    # Request correlation ID ( propagated through every node for log correlation )
    request_id: Optional[str]

    # Routing (multi-writer: intent_router, casual redirect guard, distress path)
    intent: Annotated[Optional[str], keep_latest]
    # Domain decision is distinct from legacy graph intent FACTUAL. Used to
    # preserve general / first-person / live-research routing across graph nodes.
    domain_route: Annotated[Optional[str], keep_latest]
    # General-assistant lane (no teacher corpus / citations). Declared here on
    # purpose: LangGraph drops input keys that are absent from GraphState, so
    # every `state.get("general_knowledge_mode")` branch was inert.
    general_knowledge_mode: bool

    # Retrieval
    # keep_latest reducers: the CRAG rewrite loop re-enters retrieve→rerank→grade
    # while the explain/generation lane is still ticking, so these channels can
    # receive two same-tick writes (InvalidUpdateError without a reducer).
    documents: Annotated[list, keep_latest]
    reranked_docs: Annotated[list, keep_latest]
    hyde_text: Optional[str]  # Hypothetical answer for HyDE retrieval

    # CRAG
    relevant_docs: Annotated[list, keep_latest]
    grading_reasons: Annotated[list, keep_latest]  # Reasoning for document relevance/irrelevance
    rewrite_count: Annotated[int, take_max]
    rewritten_query: Annotated[Optional[str], keep_latest]

    # Decomposition
    sub_queries: list[str]
    is_complex: bool

    # LangGraph Send API — parallel sub-query retrieval
    # sub_query: injected per-branch via Send({"sub_query": q, ...})
    # sub_results: fan-in collector; each branch appends its result list
    sub_query: Optional[str]
    sub_results: Annotated[list, collect_sub_results]

    # Tree Navigation (PageIndex-inspired)
    selected_clusters: list[int]

    # Stimulus RAG
    hints: list[str]

    # Generation (multi-writer lanes — keep_latest prevents same-tick InvalidUpdateError)
    answer: Annotated[Optional[str], keep_latest]
    citations: Annotated[list, keep_latest]

    # Telemetry only: verification marks "nothing to be faithful to"; the
    # coordinator reads it to emit NULL faithfulness instead of a measured 0.0.
    no_context: Annotated[Optional[bool], keep_latest]
    # Telemetry only: forwarded to PipelineResult / telemetry sink (glue_stages).
    orphan_citations_stripped: Annotated[Optional[bool], keep_latest]

    # Self-RAG
    is_faithful: Annotated[Optional[bool], keep_latest]

    # Self-Reflection RAG (Nir Diamant pattern)
    needs_correction: Annotated[bool, keep_latest]
    reflection_feedback: Optional[str]

    # CoVe
    verification: Annotated[Optional[dict], keep_latest]
    confidence_score: Annotated[
        Optional[float], keep_latest
    ]  # 1-10 confidence from combined verification
    faithfulness_score: Annotated[
        Optional[float], keep_latest
    ]  # Self-RAG / LettuceDetect faithfulness score

    # Guardrails
    input_blocked: bool
    output_blocked: bool
    block_reason: Optional[str]

    # Meditation
    meditation_step: int
    meditation_response: Optional[str]

    # Final (13 writer nodes across casual/distress/fallback/format lanes)
    final_answer: Annotated[Optional[str], keep_latest]
    error: Annotated[Optional[str], keep_latest]

    # Context Engineering
    context_layers: Optional[dict]  # {persona, knowledge, instructions, user_state}
    selected_docs: Optional[
        list
    ]  # post-budget survivors from context_engineer (read by generate_answer)
    # The documents generate_answer ACTUALLY built its prompt from, after its
    # own local token-budget truncation and context compression. Verification
    # must score the answer against THIS, not against `relevant_docs`.
    #
    # `relevant_docs` is an earlier snapshot written by grade_documents /
    # reranking, before context_engineer selected and generate_answer truncated.
    # Scoring against it meant a sentence grounded in the prompt's OKF or
    # knowledge-graph content had no matching text in the scorer's context and
    # was reported unsupported -- a faithfulness failure invented by a context
    # mismatch rather than by the answer. Measured live 2026-09-17: deep and
    # standard tiers (which run context_engineer) failed verification while
    # tier2_simple (which does not) passed. The lenient word-overlap heuristic
    # had masked this for as long as the real NLI detector was uninstalled.
    verification_context_docs: Optional[list]

    # Explainable Retrieval
    citation_reasoning: Annotated[dict, add_dicts]  # {url: reasoning}

    # Metrics
    metrics: Annotated[dict, add_dicts]

    # NEW: User & Language Context
    user_id: Optional[str]
    # Stable per-conversation id (anon:<session> or authed user id). Passed to
    # OpenRouter as a top-level session_id so its sticky routing can pin
    # follow-up turns to the same upstream provider node, which is required
    # for the automatic (no cache_control) prompt caching DeepSeek/Llama use.
    stable_session_id: Optional[str]
    detected_language: Optional[str]
    # Language the seeker wrote in; detected_language is the graph-internal one (English once translated).
    seeker_language: Optional[str]
    memory_context: Optional[str]
    # AMK-B-006: user-stated facts ONLY (canonical memories), kept apart from
    # memory_context, which also carries persona text and prior assistant
    # answers. This is the one slice of memory that may be used as evidence by
    # the faithfulness gate; see rag/nodes/verification.py::_verification_context.
    canonical_memory_evidence: Optional[str]
    # User-selected answer voice ("gentle" | "direct" | "poetic"); None = default.
    guru_tone: Optional[str]
    # Ephemeral attachment evidence supplied for the current turn only.
    # It is never persisted as user memory or corpus content automatically.
    attachment_context: Optional[str]
    ab_model: Optional[str]  # "primary" or "krutrim" for A/B testing
    query_tier: Annotated[Optional[str], keep_latest]  # "fast" vs "standard" vs "deep"
    complexity_score: Annotated[
        Optional[float], keep_latest
    ]  # 0.0-1.0, multi-signal score from intent_router
    model_used: Optional[str]
    model_provider: Optional[str]
    route_decision: Optional[str]
    # NEW-AI-1 (AI-011): written by generate_answer / verification / format,
    # read after format_final_answer by route_after_formatting. Undeclared, it
    # reached only the edge right after its writer and was None afterwards.
    # keep_latest: several lanes write it and parallel branches may merge.
    grounding_state: Annotated[Optional[str], keep_latest]
    # Plug-and-play pipeline handoff (rag/pipeline_registry.py): set only by
    # the first_person node when it claims the request. GraphStage extracts it
    # from the invoke result and short-circuits the stage chain with the exact
    # PipelineResult the pre-refactor bridge stage returned — parity by
    # construction. Never serialized (returned top-level from the coalescer).
    first_person_result: Optional[Any]
    first_person_related_clips: Annotated[Optional[list], keep_latest]

    # T-B14 explicit personalize opt-in: the server-looked-up served clip this
    # turn personalizes (bounded identity fields + verbatim text, resolved by
    # PersonalizeStage — never client text). Seeded by GraphStage into the
    # initial state; the first-person router yields when it is present, and
    # retrieval/generation ground on its text. None for every ordinary turn.
    personalize_clip: Optional[dict]

    # Assistant context (custom assistants + notes)
    assistant_slug: Optional[str]
    knowledge_tags: list[str]
    assistant_system_prompt: Optional[str]
    # Server-resolved retrieval authority; never populated from client tags.
    corpus_id: Optional[str]
    teacher_id: Optional[str]

    # Confidence Gate
    low_confidence_retrieval: Optional[bool]

    # Web Search (real-time temporal queries)
    needs_web_search: bool
    web_search_results: list[dict]

    # Per-node timing (R4 — structured observability)
    # Each node appends {"node_name": latency_ms} so we get full pipeline breakdown.
    # Reducer add_dicts merges timing dicts from parallel branches without overwriting.
    node_timings: Annotated[dict, add_dicts]

    # Evaluation trace (production AI reliability)
    # Machine-readable trajectory data for benchmarks and trace dashboards.
    evaluation_trace: Annotated[dict, add_dicts]

    # Context Window Budget (Phase 3.2)
    # Remaining token budget for generation, decremented as context is packed.
    # Initialized from settings.context_window_total before the generation node.
    token_budget_remaining: int

    # Confidence Tier (Phase 1.1)
    # Tier classification for P90/P99 path selection: "high" | "medium" | "low"
    # Set by intent_router based on confidence score thresholds.
    confidence_tier: Optional[str]

    # headroom CCR raw documents repository
    raw_documents: list[dict]

    # Claude-style follow-up suggestions (generated by format_final_answer)
    follow_up_suggestions: list[str]

    # Parallel distress check result (set by handle_distress_check node)
    parallel_distress_found: bool
    parallel_distress_level: Optional[str]

    # Reject-and-retry loop
    start_time: Annotated[Optional[float], keep_latest]
    retry_count: int
    _needs_retry: bool
    # NEW-AI-1 (AI-011): set by handle_meditation, read by route_after_meditation.
    _meditation_misroute: bool

    # Cache for LettuceDetect execution
    lettuce_detect_result: Optional[dict]

    # RAGFlow Gap 1 — Deep Research (recursive sufficiency retrieval)
    deep_research_done: bool
    deep_research_queries: list[str]

    # B1 — Ontology validation soft-gate (deep tier only).
    # Set by format_final_answer when query_tier == "deep". A dict with
    # supported/unsupported/contradictions/confidence/is_valid. Soft-gate:
    # never blocks or modifies the response. See services/ontology_validator.py.
    ontology_validation: Optional[dict]

    # Provenance-first retrieval evidence, produced after all channels and
    # compression complete. Kept as a single latest-write value because the
    # retrieval node is the sole producer of the final manifest.
    provenance_context: Annotated[Optional[dict], keep_latest]
    provenance_evidence_count: Annotated[int, keep_latest]
    provenance_entities_touched: Annotated[list[str], keep_latest]

    # Contradiction Resolution & Authority Hierarchy (Phase 3 Task 3)
    contradiction_detected: Annotated[Optional[bool], keep_latest]
    contradiction_meta: Annotated[Optional[dict], keep_latest]
    route_metadata: Annotated[dict, add_dicts]
    graph_entities: Annotated[list[dict], keep_latest]
    # 3-Lane Retrieval Strategy (Phase 3 Tasks 1 & 2)
    retrieval_lane: Annotated[Optional[str], keep_latest]
    lane_budget_ms: Annotated[Optional[int], keep_latest]
    lane_budget_consumed_ms: Annotated[Optional[float], keep_latest]
    retrieval_stage_times: Annotated[Optional[dict], keep_latest]
    # Honest degradation propagation from UnifiedEvidenceHarness (Section 6.3 / 26.3)
    degraded_stores: Annotated[list[str], keep_latest]
    retrieval_abstain_reason: Annotated[Optional[str], keep_latest]
    stores_unavailable: Annotated[bool, keep_latest]

    # User Profile personalization fields (read from UserProfile, written back after graph)
    persisted_spiritual_level: Optional[str]
    total_conversations: int
    total_meditations_completed: int
    codemix_preference: bool
    distress_history: Annotated[list[dict], keep_latest]
    last_distress_assessment: Optional[dict]
    recommended_course: Optional[str]
    updated_spiritual_level: Optional[str]
    topics_of_interest: list[str]
    favorite_teachings: list[str]
