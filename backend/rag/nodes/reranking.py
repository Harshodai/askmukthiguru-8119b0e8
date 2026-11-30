"""Reranking, relevance grading, and context enrichment nodes."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from langchain_core.runnables import RunnableConfig

from app.constants import IntentType
from app.tracing import trace_rag_node
from rag.compressor import compress_documents
from rag.doc_utils import doc_text
from rag.states import GraphState
from rag.timeout_utils import get_node_timeout

from . import _services
from .utils import _grounded_citation_urls, _trace_update, emit_status, log_metrics, settings

logger = logging.getLogger(__name__)

# Minimum multilingual rerank score at which grade_documents overrules the grader
# LLM's "not relevant" verdict on a cross-lingual (non-English / Indic) query.
_CROSS_LINGUAL_RESCUE_MIN_RERANK = 0.40


def _limit_rerank_candidates(documents: list[dict], query_tier: str) -> list[dict]:
    """Bound cross-encoder input for tiers without changing retrieval order.

    Per-tier caps:
      tier2_simple → 8 candidates max (keeps latency tight for simple queries)
      standard     → identity when quantized reranker is active (pool_cap governs);
                     capped at 10 when falling back to the legacy flagembedding path
      anything else → identity

    When the ONNX quantized reranker is active, an additional pool_cap
    (rag_stage1_candidate_pool, default 40) is applied. tier2_simple cap (8) still
    takes priority over pool_cap when pool_cap would be larger.
    """
    is_quantized = (
        getattr(settings, "rag_quantized_reranker_enabled", True)
        and getattr(settings, "reranker_backend", "") == "onnx_int8"
    )

    if is_quantized:
        # tier2_simple still gets its per-tier cap; everything else defers to pool_cap
        if query_tier == "tier2_simple":
            tier_cap = 8
            if len(documents) <= tier_cap:
                return documents
            logger.debug(
                "Rerank candidate budget: tier=%s %d -> %d documents",
                query_tier,
                len(documents),
                tier_cap,
            )
            return documents[:tier_cap]
        # Standard / complex: pool_cap governs
        pool_cap = int(getattr(settings, "rag_stage1_candidate_pool", 40) or 40)
        if len(documents) <= pool_cap:
            return documents  # identity preserved when already within pool cap
        return documents[:pool_cap]

    # Legacy (non-quantized) path: apply per-tier caps
    tier_cap = 8 if query_tier == "tier2_simple" else (10 if query_tier == "standard" else None)
    if tier_cap is None or len(documents) <= tier_cap:
        return documents  # identity for tier3_complex and anything within budget
    logger.debug(
        "Rerank candidate budget: tier=%s %d -> %d documents",
        query_tier,
        len(documents),
        tier_cap,
    )
    return documents[:tier_cap]


def _sanitize_web_docs_rerank_scores(web_docs: list[dict]) -> list[dict]:
    """Ensure web documents do not receive an artificial fixed 0.70 score that overrides database teachings."""
    for doc in web_docs:
        # Avoid artificial 0.70 overriding real doctrine rankings
        if doc.get("rerank_score") == 0.70:
            doc.pop("rerank_score", None)
        if "rerank_score" not in doc:
            doc["rerank_score"] = float(doc.get("score", 0.0))
    return web_docs


@trace_rag_node("rerank_documents")
@log_metrics
async def rerank_documents(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Rerank Documents (CrossEncoder) with adaptive thresholds and MMR."""
    question = state.get("rewritten_query") or state["question"]
    documents = state.get("documents", [])
    reranker = _services._reranker
    embedder = _services._embedder
    qdrant = _services._qdrant

    if not documents:
        return {"reranked_docs": []}

    await emit_status(config, "Ranking the most relevant teachings...")

    # Separate web search docs from database docs
    _WEB_CONTENT_TYPES = ("web_search", "live_logistics")
    web_docs = [doc for doc in documents if doc.get("content_type") in _WEB_CONTENT_TYPES]
    db_docs = [doc for doc in documents if doc.get("content_type") not in _WEB_CONTENT_TYPES]

    # Web docs must never receive an artificial fixed 0.70 score overriding database teachings
    web_docs = _sanitize_web_docs_rerank_scores(web_docs)

    def _apply_rerank_score_cutoff(
        docs: list[dict],
        score_key: str = "rerank_score",
        ratio: float = 0.35,
        min_keep: int = 3,
    ) -> list[dict]:
        if not docs or not getattr(settings, "rerank_score_delta_enabled", False):
            return docs
        effective_ratio = getattr(settings, "rerank_score_delta_ratio", ratio)
        scores = [doc.get(score_key, 0.0) for doc in docs]
        top_score = max(scores) if scores else 0.0
        if top_score <= 0:
            return docs
        floor = top_score * effective_ratio
        filtered = [doc for doc in docs if doc.get(score_key, 0.0) >= floor]
        # Preserve multi-chunk doctrine context only for documents meeting minimum threshold
        if len(filtered) < min_keep and len(docs) >= min_keep:
            threshold_cutoff = float(getattr(settings, "rerank_threshold_simple", 0.12))
            valid_subset = [d for d in docs[:min_keep] if d.get(score_key, 0.0) >= threshold_cutoff]
            if valid_subset:
                filtered = valid_subset
        logger.debug(
            f"Rerank score-delta: top={top_score:.3f} floor={floor:.3f} {len(docs)} -> {len(filtered)}"
        )
        return filtered

    reranked_db = []
    if db_docs:
        is_complex = state.get("is_complex", False)
        query_tier = state.get("query_tier", "")
        base_threshold = getattr(settings, "rerank_min_score", 0.2)
        # Floor must not decrease as complexity rises: complex >= simple (harder query, stricter gate).
        simple_floor = max(settings.rerank_threshold_simple, base_threshold - 0.1)
        threshold = (
            max(settings.rerank_threshold_complex, simple_floor) if is_complex else simple_floor
        )

        # Dynamic top-k by query tier — fewer chunks for simpler queries reduces
        # LLM context window usage and lowers TTFT without hurting answer quality.
        _TIER_TOP_K = {
            "fast": 3,
            "tier2_simple": 4,
            "standard": 5,
            "tier3_complex": 8,
        }
        rerank_top_k = _TIER_TOP_K.get(query_tier, getattr(settings, "rag_top_k_rerank", 10))

        # For complex queries: prefer cross-encoder (higher precision) over FlashRank
        # FlashRank is ~5× faster but sacrifices recall for multi-hop / nuanced
        # doctrinal queries.
        # NOTE: computed but never read, so tier3 does not actually force the cross-encoder yet.
        force_cross_encoder = query_tier == "tier3_complex"  # noqa: F841

        rerank_bypassed = False
        rerank_candidates = _limit_rerank_candidates(db_docs, query_tier)

        # §9 & Review §4.5: Selective reranking. If retrieval already produced high confidence
        # candidates for fast/simple tiers, skip expensive cross-encoder/ColBERT passes.
        top_initial_score = max(
            (
                float(d.get("score") or d.get("similarity") or d.get("rrf_score") or 0.0)
                for d in rerank_candidates
            ),
            default=0.0,
        )
        bypass_threshold = float(getattr(settings, "rerank_bypass_threshold", 0.85))
        bypass_enabled = not getattr(settings, "is_production", False)

        if (
            bypass_enabled
            and query_tier in ("fast", "tier2_simple")
            and top_initial_score >= bypass_threshold
        ):
            logger.info(
                "Reranking bypassed: high initial retrieval confidence (top=%.3f >= %.3f, tier=%s)",
                top_initial_score,
                bypass_threshold,
                query_tier,
            )
            for d in rerank_candidates:
                if "rerank_score" not in d:
                    d["rerank_score"] = float(
                        d.get("score") or d.get("similarity") or d.get("rrf_score") or 0.75
                    )
            reranked_db = sorted(
                rerank_candidates,
                key=lambda d: d.get("rerank_score", 0.0),
                reverse=True,
            )[:rerank_top_k]
            rerank_bypassed = True
        elif (
            getattr(settings, "use_flashrank", False)
            or getattr(settings, "reranker_backend", "") == "onnx_int8"
        ) and reranker is not None:
            reranked_db = await reranker.rerank(
                question,
                rerank_candidates,
                top_k=rerank_top_k,
                min_score=threshold,
            )
        else:
            reranked_db = await embedder.cascaded_rerank(
                question,
                rerank_candidates,
                cross_top_k=rerank_top_k,
                min_score=threshold,
            )

    # ponytail: Gap 2 — important_kwd post-rerank additive boost.
    if getattr(settings, "important_kwd_boost_enabled", True) and reranked_db:
        boost_per_term = getattr(settings, "important_kwd_boost_per_term", 0.2)
        query_terms = {t.lower() for t in re.findall(r"\b\w{3,}\b", question)}
        for doc in reranked_db:
            kwd_meta = doc.get("metadata", {}).get("important_kwd", [])
            if not kwd_meta:
                continue
            overlap = len({k.lower() for k in kwd_meta} & query_terms)
            if overlap > 0:
                doc["rerank_score"] = min(
                    doc.get("rerank_score", 0.0) + boost_per_term * overlap, 1.0
                )
        reranked_db.sort(key=lambda d: d.get("rerank_score", 0.0), reverse=True)

    # Teaching boost: prioritize docs from user's favorite teachings
    favorite_teachings = state.get("favorite_teachings", [])
    if favorite_teachings and reranked_db:
        reranked_db = reranker.teaching_boost(reranked_db, favorite_teachings)

    # Apply score-delta cutoff to keep fewer but better chunks
    reranked_db = _apply_rerank_score_cutoff(reranked_db)

    # Apply MMR selection to database documents if they exceed the budget
    web_docs_count = len(web_docs)
    db_budget = max(0, settings.rag_top_k_retrieval - web_docs_count)
    if len(reranked_db) > db_budget and db_budget > 0:
        # Reuse dense embeddings ColBERT already computed in cascaded_rerank
        # (encode_with_colbert) instead of re-encoding identical text.
        missing_idx = [i for i, doc in enumerate(reranked_db) if "_dense_embedding" not in doc]
        if missing_idx:
            missing_texts = [reranked_db[i]["text"] for i in missing_idx]
            batch_enc = await asyncio.to_thread(embedder.encode_batch, missing_texts)
            for i, dense_vec in zip(missing_idx, batch_enc["dense"]):
                reranked_db[i]["_dense_embedding"] = dense_vec
        doc_embeddings = [doc["_dense_embedding"] for doc in reranked_db]

        query_enc = await asyncio.to_thread(embedder.encode_single_full, question)
        query_emb = query_enc["dense"]

        reranked_db = qdrant.mmr_select(
            query_embedding=query_emb,
            documents=reranked_db,
            doc_embeddings=doc_embeddings,
            top_k=db_budget,
            lambda_param=0.7,
        )
    elif db_budget == 0:
        reranked_db = []

    # For live logistics, web search results lead; for doctrine queries, database docs lead
    intent = state.get("intent", "")
    if intent in (IntentType.LIVE_LOGISTICS.value, "LIVE_LOGISTICS"):
        reranked = web_docs + reranked_db
    else:
        reranked = reranked_db + web_docs

    # LITM (Lost-in-the-Middle) mitigation: for K>=6, place the two highest-
    # scoring documents (by actual ``rerank_score``) at the first and last
    # positions so the LLM sees them at the edges of the context window where
    # attention is strongest.
    if len(reranked) >= 6:
        sorted_by_score = sorted(reranked, key=lambda d: d.get("rerank_score", 0.0), reverse=True)
        best = sorted_by_score[0]
        second_best = sorted_by_score[1]
        rest = [d for d in reranked if d is not best and d is not second_best]
        reranked = [best] + rest + [second_best]

    if getattr(settings, "retrieval_channel_provenance_enabled", False):
        for d in reranked:
            d["post_rerank_score"] = float(d.get("rerank_score") or d.get("score") or 0.0)

    logger.info(
        f"Reranked total={len(documents)} (web={len(web_docs)}, db={len(db_docs)}) -> "
        f"final={len(reranked)} documents"
    )
    return {
        "reranked_docs": reranked,
        "evaluation_trace": _trace_update(
            state,
            reranked_count=len(reranked),
            reranked_sources=_grounded_citation_urls(reranked),
            rerank_bypassed=rerank_bypassed,
        ),
    }


@trace_rag_node("grade_documents")
@log_metrics
async def grade_documents(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """CRAG: Grade documents using rerank score confidence, escalating to LLM grading only for ambiguous scores."""
    ollama = _services._ollama
    embedder = _services._embedder

    if state.get("query_tier") in ("fast", "tier2_simple"):
        reranked_docs = state.get("reranked_docs", [])
        relevant = sorted(reranked_docs, key=lambda d: d.get("rerank_score", 0.0), reverse=True)[:3]
        state["grading_reasons"] = ["Simple query bypass" for _ in relevant]
        logger.info(
            f"CRAG batch: simple query tier, bypassing grading, accepted {len(relevant)} docs"
        )
        return {
            "relevant_docs": relevant,
            "high_confidence_retrieval": True,
            "evaluation_trace": _trace_update(
                state,
                relevant_count=len(relevant),
                relevant_sources=_grounded_citation_urls(relevant),
                high_confidence_retrieval=True,
            ),
        }

    reranked_docs = state.get("reranked_docs", [])
    if not reranked_docs:
        return {"relevant_docs": []}

    rerank_scores = [
        d.get("rerank_score") for d in reranked_docs if d.get("rerank_score") is not None
    ]
    min_score = float(getattr(settings, "rerank_min_score", 0.20))
    fallback_floor = float(getattr(settings, "rerank_fallback_floor", 0.12))

    if rerank_scores:
        top_score = max(rerank_scores)
        if top_score < min_score:
            if top_score < fallback_floor:
                logger.warning(
                    f"Confidence gate: top rerank score {top_score:.3f} < fallback floor {fallback_floor:.3f}. "
                    f"Rejecting {len(reranked_docs)} docs."
                )
                return {
                    "relevant_docs": [],
                    "low_confidence_retrieval": True,
                    "evaluation_trace": _trace_update(
                        state,
                        relevant_count=0,
                        low_confidence=True,
                        top_rerank_score=round(top_score, 4),
                    ),
                }
            logger.info(
                f"Confidence gate: top rerank score {top_score:.3f} < min {min_score}, "
                f"but >= fallback floor {fallback_floor:.3f}. Preserving candidate documents for grading/generation."
            )
            crag_floor = max(
                fallback_floor, top_score * getattr(settings, "crag_score_delta_ratio", 0.5)
            )
            before_count = len(reranked_docs)
            reranked_docs = [
                doc
                for doc in reranked_docs
                if (float(doc.get("rerank_score") or 0.0)) >= crag_floor
            ]
            if before_count != len(reranked_docs):
                logger.info(
                    f"Dynamic fallback floor applied: top={top_score:.3f} floor={crag_floor:.3f} "
                    f"{before_count} -> {len(reranked_docs)} docs"
                )
        else:
            # CRAG relevance floor: drop docs that fall below a fraction of the top score
            crag_floor = top_score * getattr(settings, "crag_score_delta_ratio", 0.5)
            crag_floor = max(crag_floor, min_score)
            before_count = len(reranked_docs)
            reranked_docs = [
                doc
                for doc in reranked_docs
                if (float(doc.get("rerank_score") or 0.0)) >= crag_floor
            ]
            if before_count != len(reranked_docs):
                logger.info(
                    f"CRAG floor applied: top={top_score:.3f} floor={crag_floor:.3f} "
                    f"{before_count} -> {len(reranked_docs)} docs"
                )

    intent = state.get("intent", "FACTUAL")
    if intent == "DISTRESS":
        relevant = reranked_docs[:3]
        state["grading_reasons"] = ["Distress intent bypass" for _ in relevant]
        logger.info(
            f"CRAG batch: DISTRESS intent, bypassing grading, accepted {len(relevant)} docs"
        )
        return {
            "relevant_docs": relevant,
            "evaluation_trace": _trace_update(
                state,
                relevant_count=len(relevant),
                relevant_sources=_grounded_citation_urls(relevant),
            ),
        }

    # Adaptive score confidence bands:
    # 1. High confidence band: score >= skip_conf -> definitely relevant by reranker score
    # 2. Ambiguous band: score < skip_conf -> escalate to LLM document grading
    skip_conf = getattr(settings, "crag_skip_confidence", 0.75)

    high_conf_docs = [
        d for d in reranked_docs if (float(d.get("rerank_score") or 0.0)) >= skip_conf
    ]
    ambiguous_docs = [d for d in reranked_docs if (float(d.get("rerank_score") or 0.0)) < skip_conf]

    # If all retained docs have high confidence, or skip_conf is exceeded across sufficient docs:
    if len(ambiguous_docs) == 0 and len(high_conf_docs) > 0:
        relevant = high_conf_docs[: settings.rag_top_k_rerank]
        state["grading_reasons"] = ["High-confidence rerank bypass" for _ in relevant]
        logger.info(
            f"CRAG batch: all {len(high_conf_docs)} docs >= {skip_conf} rerank confidence, "
            f"skipping LLM grading, accepted {len(relevant)} docs"
        )
        return {
            "relevant_docs": relevant,
            "high_confidence_retrieval": True,
            "evaluation_trace": _trace_update(
                state,
                relevant_count=len(relevant),
                relevant_sources=_grounded_citation_urls(relevant),
                grading_skipped_high_confidence=True,
                high_confidence_retrieval=True,
            ),
        }

    # Escalate to LLM document grading ONLY for ambiguous docs
    await emit_status(config, "Filtering for relevance...")
    question = state.get("rewritten_query") or state["question"]

    relevant_from_ambiguous = []
    ambiguous_reasons = []

    if ambiguous_docs and ollama is not None:
        try:
            doc_texts = [doc["text"] for doc in ambiguous_docs]
            t_out = get_node_timeout("grade_documents", 20.0)
            if hasattr(ollama, "grade_relevance"):
                all_results = await ollama.grade_relevance(
                    question=question, doc_texts=doc_texts, timeout=t_out
                )
            elif hasattr(ollama, "batch_grade_relevance"):
                all_results = await ollama.batch_grade_relevance(
                    query=question, documents=doc_texts, timeout=t_out
                )
            else:
                all_results = [{"relevant": True, "reason": "Ambiguous doc accepted"}] * len(
                    doc_texts
                )

            # Cross-lingual / Indic query awareness (fixes golden_028 Kannada / Indic false-rejections)
            lang = state.get("detected_language") or state.get("query_language") or "en"
            has_indic_script = bool(
                re.search(r"[\u0900-\u0D7F]", str(question) + str(state.get("question", "")))
            )
            is_cross_lingual = (lang != "en") or has_indic_script

            if isinstance(all_results, list):
                # ``zip`` truncates to the shorter list, so a grader that returns fewer
                # verdicts than documents used to make the tail documents vanish without
                # a reason. Every document is now accounted for exactly once, and a
                # document the grader did not judge is KEPT as indeterminate (the
                # pre-existing fail-open behaviour) with a reason that says so.
                for position, doc in enumerate(ambiguous_docs):
                    res = all_results[position] if position < len(all_results) else None
                    if not isinstance(res, dict):
                        # No verdict for this document (missing entry, None, or a
                        # non-dict reply). Keep it; never treat silence as "no".
                        relevant_from_ambiguous.append(doc)
                        ambiguous_reasons.append("Ambiguous doc kept: grader returned no verdict")
                        continue

                    raw_verdict = res.get("relevant")
                    if res.get("indeterminate") is True or raw_verdict is None:
                        # The grader failed to produce a parseable verdict. Keeping the
                        # doc is the documented contract, but it is not evidence: say so
                        # in the reason so a caller can tell a real grade from a failure.
                        relevant_from_ambiguous.append(doc)
                        ambiguous_reasons.append(
                            str(res.get("reason") or "Ambiguous doc kept: grader indeterminate")
                        )
                        continue

                    is_rel = bool(raw_verdict)
                    if not is_rel and is_cross_lingual:
                        # The small grader LLM says "no" to Indic queries against English docs.
                        # Overrule it only on the multilingual reranker's own evidence. A doctrine
                        # keyword in the doc is NOT evidence: terms like "beautiful state" appear
                        # across most of the corpus regardless of what was asked.
                        # ponytail: threshold is unmeasured; calibrate on a held-out Indic set.
                        if doc.get("rerank_score", 0.0) >= _CROSS_LINGUAL_RESCUE_MIN_RERANK:
                            is_rel = True
                            res = {
                                "relevant": True,
                                "reason": "Cross-lingual semantic match preserved (Indic query)",
                            }

                    if is_rel:
                        relevant_from_ambiguous.append(doc)
                        ambiguous_reasons.append(
                            str(res.get("reason") or "Ambiguous doc verified by LLM")
                        )
            else:
                relevant_from_ambiguous.extend(ambiguous_docs[:3])
                ambiguous_reasons.extend(["Ambiguous doc fallback" for _ in ambiguous_docs[:3]])
        except Exception as e:
            logger.warning(
                f"Grading failed for ambiguous docs: {e}. Falling back to top reranked ambiguous docs."
            )
            fallback_ambiguous = ambiguous_docs[:3]
            relevant_from_ambiguous.extend(fallback_ambiguous)
            ambiguous_reasons.extend([f"Grading fallback: {e}" for _ in fallback_ambiguous])
    elif ambiguous_docs:
        relevant_from_ambiguous.extend(ambiguous_docs[:3])
        ambiguous_reasons.extend(
            ["No LLM available, keeping top ambiguous docs" for _ in ambiguous_docs[:3]]
        )

    high_conf_reasons = ["High-confidence rerank score" for _ in high_conf_docs]
    all_reasons = high_conf_reasons + ambiguous_reasons
    state["grading_reasons"] = all_reasons

    # Combine high confidence docs and LLM-verified ambiguous docs
    combined_relevant = high_conf_docs + relevant_from_ambiguous

    # Separate web vs db docs for compression
    web_docs = [
        doc
        for doc in combined_relevant
        if doc.get("content_type") in ("web_search", "live_logistics")
    ]
    db_docs = [
        doc
        for doc in combined_relevant
        if doc.get("content_type") not in ("web_search", "live_logistics")
    ]

    # Compress only the relevant DB documents (do not compress temporal web search results)
    if db_docs and embedder is not None and hasattr(embedder, "_reranker"):
        try:
            db_docs = await asyncio.to_thread(
                compress_documents,
                question,
                db_docs,
                embedder._reranker,
                threshold=settings.rerank_floor,
                min_sentences=2,
            )
        except Exception as e:
            logger.warning(f"Document compression failed: {e}. Keeping uncompressed.")

    relevant = (web_docs + db_docs)[: getattr(settings, "rag_top_k_rerank", 5)]

    # Compute context sufficiency from grading results (replaces separate check_context_sufficiency node)
    context_sufficient = True
    if relevant:
        high_docs = [d for d in relevant if (float(d.get("rerank_score") or 0.0)) >= 0.65]
        moderate_docs = [d for d in relevant if (float(d.get("rerank_score") or 0.0)) >= 0.45]
        context_sufficient = len(high_docs) >= 1 or len(moderate_docs) >= 1
    else:
        context_sufficient = False

    if reranked_docs:
        try:
            from app.metrics import RETRIEVAL_RELEVANCE_RATIO

            RETRIEVAL_RELEVANCE_RATIO.set(len(relevant) / len(reranked_docs))
        except Exception as _e:
            logger.debug("[reranking node] suppressed non-critical error: %s", _e)

    logger.info(
        f"CRAG batch: {len(relevant)}/{len(reranked_docs)} docs passed relevance check "
        f"(high_conf={len(high_conf_docs)}, ambiguous_graded={len(ambiguous_docs)}, context_sufficient={context_sufficient})"
    )
    return {
        "relevant_docs": relevant,
        "low_confidence_retrieval": not context_sufficient,
        "grading_reasons": all_reasons,
        "evaluation_trace": _trace_update(
            state,
            relevant_count=len(relevant),
            relevant_sources=_grounded_citation_urls(relevant),
            high_conf_count=len(high_conf_docs),
            ambiguous_count=len(ambiguous_docs),
        ),
    }


@trace_rag_node("enrich_context")
@log_metrics
async def enrich_context(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Fetch neighbor chunks for the top relevant documents (RAG Made Simple Ch 8)."""
    relevant_docs = state.get("relevant_docs", [])
    qdrant = _services._qdrant

    if not getattr(settings, "enrichment_window_enabled", False):
        return {"relevant_docs": relevant_docs}

    if state.get("query_tier") in ("fast", "tier2_simple"):
        logger.info("Enrich context: bypassing for simple query tier")
        return {"relevant_docs": relevant_docs}

    window_size = int(
        getattr(settings, "enrichment_window_size", settings.rag_context_window)
        or settings.rag_context_window
    )
    if not relevant_docs or window_size <= 0:
        return {"relevant_docs": relevant_docs}

    await emit_status(config, "Gathering surrounding context...")
    enriched_docs = []
    seen_hashes = set()
    max_budget_chars = int(getattr(settings, "generation_compression_max_chars", 1500)) * 4
    current_chars = 0

    from app.metrics import ENRICHMENT_WINDOW_EXPANSIONS_TOTAL

    # LightRAG global-graph enrichment: explicitly disabled (2026-09-06).
    # Previously gated only by `_lightrag_svc.rag` being unset, which happened
    # to be true in production but was an implementation detail, not an
    # intentional gate — Step 11's fix to the neighbor-chunk lookup below
    # introduced a real `await` between this task's creation and its `.done()`
    # check, which would have let this path fire for the first time had `.rag`
    # ever become populated. Per the retrieval audit, `mode="global"` runs
    # LightRAG's community-detection synthesis, which needs typed graph
    # structure this corpus doesn't have (Neo4j is ~100% generic `DIRECTED`
    # edges) — not worth the latency risk (up to 3s) for near-zero signal.
    # Matches the explicit `lightrag=None` disablement already used on the
    # hot retrieval path (retrieve_for_single_query call sites).

    top_docs = relevant_docs[:3]
    neighbor_results: dict[int, object] = {}
    _eligible_idx = [
        i
        for i, doc in enumerate(top_docs)
        if doc.get("source_url")
        and doc.get("chunk_index") is not None
        and doc.get("content_type") not in ("web_search", "live_logistics")
    ]
    if _eligible_idx:
        _fetched = await asyncio.gather(
            *[
                asyncio.to_thread(
                    qdrant.get_neighbor_chunks,
                    top_docs[i].get("source_url"),
                    top_docs[i].get("chunk_index"),
                    window=window_size,
                )
                for i in _eligible_idx
            ],
            return_exceptions=True,
        )
        neighbor_results = dict(zip(_eligible_idx, _fetched))

    for i, doc in enumerate(top_docs):
        # Bypass neighbor lookup for web search results since they are not in Qdrant
        if i in neighbor_results:
            neighbors = neighbor_results[i]
            if isinstance(neighbors, Exception) or not neighbors:
                # Circuit-open or transient Qdrant failure or empty neighbors: degrade to the
                # un-enriched doc rather than failing or dropping it.
                if isinstance(neighbors, Exception):
                    logger.debug(f"Neighbor lookup skipped: {neighbors}")
                    ENRICHMENT_WINDOW_EXPANSIONS_TOTAL.labels(outcome="error").inc()
                else:
                    ENRICHMENT_WINDOW_EXPANSIONS_TOTAL.labels(outcome="noop").inc()
                h = hash(doc_text(doc)[:100])
                if h not in seen_hashes:
                    seen_hashes.add(h)
                    enriched_docs.append(doc)
                    current_chars += len(doc_text(doc))
                continue

            expanded_any = False
            for n in neighbors:
                n_text = n.get("text", "")
                if current_chars + len(n_text) > max_budget_chars and enriched_docs:
                    ENRICHMENT_WINDOW_EXPANSIONS_TOTAL.labels(outcome="budget_trimmed").inc()
                    break
                h = hash(n_text[:100])
                if h not in seen_hashes:
                    seen_hashes.add(h)
                    enriched_docs.append(n)
                    current_chars += len(n_text)
                    expanded_any = True

            if expanded_any:
                ENRICHMENT_WINDOW_EXPANSIONS_TOTAL.labels(outcome="expanded").inc()
            else:
                ENRICHMENT_WINDOW_EXPANSIONS_TOTAL.labels(outcome="noop").inc()
        else:
            h = hash(doc_text(doc)[:100])
            if h not in seen_hashes:
                seen_hashes.add(h)
                enriched_docs.append(doc)
                current_chars += len(doc_text(doc))

    for doc in relevant_docs[3:]:
        d_text = doc_text(doc)
        if current_chars + len(d_text) > max_budget_chars and enriched_docs:
            break
        h = hash(d_text[:100])
        if h not in seen_hashes:
            seen_hashes.add(h)
            enriched_docs.append(doc)
            current_chars += len(d_text)

    logger.info(
        f"Enriched {len(relevant_docs)} -> {len(enriched_docs)} chunks using window={window_size}"
    )
    return {"relevant_docs": enriched_docs}
    return {"relevant_docs": enriched_docs}
