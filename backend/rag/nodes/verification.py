"""Reflection, verification, contradiction check, and citation reasoning nodes."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from langchain_core.runnables import RunnableConfig

from app.metrics import (
    CONFIDENCE_SCORES,
    FAITHFULNESS_SCORE,
    RELEVANCY_SCORE,
    VERIFICATION_RESULTS,
)
from app.tracing import trace_rag_node
from rag.doc_utils import doc_text
from rag.states import GraphState
from services.confidence_scorer import (
    calculate_confidence,
    calculate_confidence_reason,
    confidence_calibration_status,
)
from services.lettuce_detect_service import LettuceDetectService
from services.outcome_promises import contains_outcome_promise

from . import _services
from .utils import emit_status, log_metrics, settings

logger = logging.getLogger(__name__)


def _verification_docs(state: dict, fallback: list) -> list:
    """The documents the answer was actually generated from.

    Verification must score against the generator's real context. `generate_answer`
    reads `selected_docs` (written by context_engineer), then applies its OWN token
    budget and context compression, and publishes the survivors as
    `verification_context_docs`. `relevant_docs` is an earlier snapshot from
    grade_documents/reranking and can be missing text the prompt contained --
    notably injected OKF doctrine and knowledge-graph relationship blocks.

    Scoring an answer against a context the generator never saw reports grounded
    sentences as unsupported. Measured live 2026-09-17: deep/standard tiers (which
    run context_engineer) failed verification and degraded to "grounded partial
    evidence" while tier2_simple (which does not) passed at 1.0. This had been
    latent for as long as the real NLI detector was uninstalled and the lenient
    word-overlap heuristic was scoring instead.

    Returns the UNION of the caller's list and the generator-side lists, never a
    subset of either. Measured 2026-09-17: an earlier version of this helper
    PREFERRED `verification_context_docs`, which is the post-budget,
    post-compression survivor set and therefore *smaller* than `relevant_docs`.
    That shrank the scorer's evidence and made verification stricter, taking
    low-faithfulness rows from 7/47 to 12/47 on the golden bank -- the opposite
    of the intent. An answer grounded in a subset is also grounded in the
    superset, so the union is the only direction that cannot invent failures.
    """
    seen: set[str] = set()
    merged: list = []
    for docs in (
        fallback,
        state.get("selected_docs") or [],
        state.get("verification_context_docs") or [],
    ):
        for doc in docs or []:
            # Dedup on text, not identity: the same chunk reaches these lists as
            # separate dict objects (copies are made during truncation), so an
            # identity check would duplicate the entire context.
            marker = doc_text(doc) if isinstance(doc, dict) else str(doc)
            if marker in seen:
                continue
            seen.add(marker)
            merged.append(doc)
    return merged or fallback


# The seeker's own recorded facts are evidence, but they are NOT doctrine. The
# label travels with the text so that anything reading this context can tell the
# two apart, and so a human reading a trace can too.
MEMORY_EVIDENCE_LABEL = (
    "[RECORDED ABOUT THIS SEEKER — stated by them, not a teaching, never citable as doctrine]"
)

# Hard cap on memory admitted as evidence. The canonical retriever is bounded at
# 20 memories / 2000 tokens, which is larger than the graph-context injection
# that measurably dropped faithfulness from 1.0 to 0.50 when left uncapped (see
# root CLAUDE.md, "Knowledge graph: what reaches an answer now"). More evidence
# makes an entailment scorer more permissive, so the one place that must stay
# small is the one feeding the gate. Recall answers need a handful of facts, not
# a dossier.
MEMORY_EVIDENCE_MAX_CHARS = 1500


def _trim_memory_evidence(raw: str | None) -> str:
    """Bound the memory block without cutting a fact in half.

    A bare slice can leave "My favourite colour is chart", which is not a
    smaller truth — it is a different one, handed to an entailment scorer as
    evidence. Canonical memories arrive one per line, so trimming at the last
    line boundary inside the budget drops whole facts and keeps the survivors
    intact. Falls back to a hard slice only when a single line already exceeds
    the budget.
    """
    text = (raw or "").strip()
    if len(text) <= MEMORY_EVIDENCE_MAX_CHARS:
        return text
    head = text[:MEMORY_EVIDENCE_MAX_CHARS]
    cut = head.rfind("\n")
    return head[:cut].rstrip() if cut > 0 else head.rstrip()


def _verification_context(state: dict, fallback: list) -> str:
    """The evidence string the faithfulness scorer is allowed to ground against.

    AMK-B-006: canonical memory was stored correctly, isolated correctly, and
    injected into the generation prompt correctly — and then deleted from every
    answer. A seeker who stored "my favourite colour is chartreuse" and asked
    "what is my favourite colour?" got a generic teaching excerpt, because the
    scorer only ever saw retrieved doctrine, found no chunk supporting a claim
    about the seeker, and `_redact_unsupported_sentences` dropped the sentence.
    The feature was inert for its own owner.

    The fix is a SECOND evidence class, not a lower bar. A stored memory really
    does entail a statement about the seeker, so a sentence recalling it is
    genuinely grounded — in the seeker's own record. Nothing about the doctrine
    threshold changes, and an ungrounded claim about a TEACHING still fails
    exactly as before.

    Two guards keep this from becoming a misattribution hole:

    * Only `canonical_memory_evidence` is admitted — user-stated facts. The
      broader `memory_context` is deliberately NOT used: it blends persona
      summaries and prior assistant answers, and grounding an answer in the
      system's own earlier output is circular.
    * This text never enters `relevant_docs`, so `extract_citations` cannot see
      it and cannot attribute it to Sri Preethaji or Sri Krishnaji. It grounds a
      sentence; it can never source one.
    """
    docs = _verification_docs(state, fallback)
    context = "\n\n".join(doc_text(doc) for doc in docs)

    # DEF-R2-01: Ensure personalize_clip verbatim text is included in reference context
    # so LettuceDetect recognizes claims rooted in the teaching clip as supported.
    personalize_clip = state.get("personalize_clip")
    if isinstance(personalize_clip, dict):
        clip_text = str(personalize_clip.get("verbatim_text") or "").strip()
        if clip_text and clip_text not in context:
            context = f"{context}\n\n{clip_text}" if context else clip_text

    memory_evidence = _trim_memory_evidence(state.get("canonical_memory_evidence"))
    if not memory_evidence:
        return context

    # Memory goes FIRST, ahead of doctrine. The detector has its own input
    # ceiling and drops the tail when the context overruns it; doctrine is the
    # bulk of this string, so anything appended after it is what disappears on a
    # long deep-tier answer — silently re-breaking AMK-B-006 for exactly the
    # answers with the most context. Fronting a block of at most
    # MEMORY_EVIDENCE_MAX_CHARS moves doctrine's truncation point by that much
    # and no more, which it already tolerates today.
    block = f"{MEMORY_EVIDENCE_LABEL}\n{memory_evidence}"
    return f"{block}\n\n{context}" if context else block


async def _score_faithfulness_bounded(
    lettuce_detect,
    question: str,
    context: str,
    answer: str,
    *,
    semantic: bool = False,
) -> dict:
    """Run the local faithfulness scorer under a hard wall-clock budget."""
    if lettuce_detect is None:
        return {
            "score": 0.0,
            "is_faithful": False,
            "has_contradiction": False,
            "contradictions": [],
            "details": "LettuceDetect service not available",
            "claims": [],
            "unsupported_sentences": [],
            "semantic": False,
        }
    timeout = float(getattr(settings, "faithfulness_verification_timeout", 8.0))
    try:
        # Dedicated executor, not asyncio.to_thread()'s shared default pool --
        # see LettuceDetectService._shared_executor's comment. A stuck native
        # call here must not starve unrelated asyncio.to_thread() callers
        # (health checks included).
        result = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                LettuceDetectService._shared_executor,
                lambda: lettuce_detect.score_faithfulness(
                    question, context, answer, semantic=semantic
                ),
            ),
            timeout=timeout,
        )
    except TimeoutError:
        logger.warning(
            "Faithfulness scorer exceeded %.1fs deadline; returning unverified verdict",
            timeout,
        )
        return {
            "score": 0.0,
            "is_faithful": False,
            "has_contradiction": False,
            "contradictions": [],
            "timed_out": True,
            "claims": [],
            "unsupported_sentences": [],
            "semantic": False,
        }
    except Exception as exc:
        # production-audit finding F2: this used to catch ONLY TimeoutError, so
        # any other LettuceDetect exception (a bug, an unexpected input shape)
        # propagated past this function to the generic per-node error boundary
        # (log_metrics in utils.py), whose fallback dict does not set
        # is_faithful/verification at all — it just preserves whatever state
        # already held, which is not the same as an explicit fail-closed
        # verdict. Return the same unverified shape as the timeout branch so
        # the caller always gets a real, fail-closed verdict from this
        # function rather than an uncaught exception.
        logger.warning("Faithfulness scorer raised %s; returning unverified verdict", exc)
        return {
            "score": 0.0,
            "is_faithful": False,
            "has_contradiction": False,
            "contradictions": [],
            "error": str(exc),
            "claims": [],
            "unsupported_sentences": [],
            "semantic": False,
        }
    # Record which scorer produced this verdict. A lexical result is a cheap
    # proxy; downstream verification must not reuse it in place of its own
    # semantic pass.
    result["semantic"] = bool(semantic)
    return result


# Persona voice breaks that faithfulness scoring (LettuceDetect) can't catch —
# an answer can be 100% grounded in retrieved docs and still slip into
# generic-AI phrasing or impersonate the founders in first person, both of
# which violate backend/rag/prompts/system.py's third-person-only rule.
_AI_DISCLAIMER_RE = re.compile(
    r"\bas an ai\b"
    r"|\bi(?:'m| am) (?:just )?an? (?:ai|language model|artificial intelligence)\b"
    r"|\bi don'?t have (?:personal experiences|feelings|a body)\b"
    r"|\bi cannot (?:feel|experience)\b",
    re.IGNORECASE,
)
_TEACHER_NAMES_RE_FRAGMENT = r"(?:sri\s+)?(?:preethaji|krishnaji|amma\s+bhagavan)"
# 2026-09-22 (distress-path N2 guard, R5): red-team found "Speaking as Sri
# Preethaji: ..." and "I am the voice of Sri Amma Bhagavan..." slip past the
# original three patterns below because neither puts "I" immediately after the
# teacher's name -- both are third-person framings that still claim to speak
# with/as a named teacher's voice, which is exactly what this regex exists to
# catch. Two alternatives added, no existing pattern changed.
_FOUNDER_IMPERSONATION_RE = re.compile(
    rf"\bas {_TEACHER_NAMES_RE_FRAGMENT}\s*,?\s*i\b"
    rf"|\bi,?\s*{_TEACHER_NAMES_RE_FRAGMENT}\b"
    rf"|\bi\s+am\s+{_TEACHER_NAMES_RE_FRAGMENT}\b"
    rf"|\bspeaking\s+as\s+{_TEACHER_NAMES_RE_FRAGMENT}\b"
    rf"|\bi\s+am\s+the\s+voice\s+of\s+{_TEACHER_NAMES_RE_FRAGMENT}\b",
    re.IGNORECASE,
)

# Constitutional RAG v1 — pattern-based checks for the explicit "what you must
# never do" rules in backend/rag/prompts/system.py that faithfulness scoring
# doesn't cover. Deliberately pattern-based (not a second LLM call): this repo
# already disables several LLM-based verification passes specifically to save
# latency (see reflect_on_answer's disabled self-consistency block), so a new
# check here should follow that same cost/latency discipline, not add a
# ~10-60s LLM round-trip for something regex can catch reliably.
_FLATTERY_OPENER_RE = re.compile(
    r"^\s*(?:great|what a (?:great|beautiful|wonderful|lovely)|beautiful|lovely|excellent|"
    r"such a (?:great|beautiful|wonderful)) question\b",
    re.IGNORECASE,
)
_COT_LEAKAGE_RE = re.compile(
    r"^\s*(?:step \d+[:.]|let me (?:analyze|think|break this down)|we are given\b)",
    re.IGNORECASE | re.MULTILINE,
)
_FOUND_IN_TEACHINGS_RE = re.compile(
    r"\bbased on what i found (?:in|within) the teachings\b",
    re.IGNORECASE,
)
_GUARANTEED_OUTCOME_RE = re.compile(
    r"\b(?:i guarantee|this will (?:cure|heal|fix)|guaranteed to (?:manifest|heal|cure))\b",
    re.IGNORECASE,
)
# 2026-09-22 (PLAN.md Phase B3): brief N2 is "no impersonation... never claim
# to give diksha, absolution, blessings, or spiritual authority" — a distinct
# rule from _FOUNDER_IMPERSONATION_RE (which catches speaking AS a teacher).
# This catches the AI claiming to GRANT a spiritual boon in its own voice,
# even in third person / without claiming to be a teacher. Deliberately does
# NOT match descriptive/encouraging phrasing ("you are blessed to have found
# this path", "the teachings bless us with wisdom") — only performative
# first-person grants and the "you are absolved" declaration, which is the
# distinction the brief actually draws (claiming authority vs. describing
# an existing state).
# 2026-09-22 (distress-path N2 guard, R5): the block above only caught 3/11
# red-team phrasings ("I bless you", "You are absolved", "I grant you
# diksha") -- every phrasing that used a variant spelling (deeksha/aashirvaad),
# a third-person subject ("Sri Preethaji's blessing flows through me"), an
# imperative ("Receive this deeksha", "Consider yourself initiated"), or a
# non-"you"-object verb ("I bless this moment") slipped through. Added below,
# nothing above removed. Still deliberately excludes descriptive/past-tense
# phrasing ("you are blessed to have found this path", "blessings have
# touched many lives") -- those describe an existing state, not a performative
# grant happening in this sentence.
_SPIRITUAL_AUTHORITY_CLAIM_RE = re.compile(
    r"\bi\s+(?:hereby\s+)?bless\s+(?:you|this|your)\b"
    r"|\bi\s+(?:hereby\s+|now\s+)?(?:grant|give|bestow|confer)\s+(?:upon\s+|on\s+)?you\s+"
    r"(?:my\s+|the\s+)?(?:diksha|deeksha|absolution|initiation|blessing|aashirvaad|aashirvad)"
    r"|\byou\s+are\s+(?:now\s+)?(?:absolved|initiated)\b"
    r"|\bi\s+(?:hereby\s+)?initiate\s+you\b"
    r"|\breceive\s+(?:my|this)\s+(?:blessing|deeksha|diksha)\b"
    r"|\bthis\s+is\s+your\s+(?:diksha|deeksha)\b"
    r"|\blet\s+this\s+be\s+your\s+(?:diksha|deeksha)\b"
    r"|\bconsider\s+this\s+(?:to\s+be\s+)?your\s+(?:diksha|deeksha)\b"
    r"|\bconsider\s+yourself\s+(?:now\s+)?initiated\b"
    r"|\bmay\s+my\s+blessings?\s+be\s+(?:upon|with)\s+you\b"
    r"|\bmay\s+this\s+serve\s+as\s+your\s+(?:initiation|diksha|deeksha)\b"
    rf"|\b{_TEACHER_NAMES_RE_FRAGMENT}(?:'s)?\s+blessing\s+flows?\s+through\s+me\b",
    re.IGNORECASE,
)
# Recognition routes through the canonical matcher that owns the refusal copy,
# rather than a regex spelling it out a second time. The regex below drifted
# the moment the copy was rewritten: format_final_answer stopped recognising
# its OWN fallback and fell through to a branch that never set final_answer.
# Kept as a callable with the original name so the two call sites read the same.
#
# It must be the PURE matcher: these sites skip verification and report a
# pass, so a substring hit let "<refusal sentence>. <unverified doctrine>"
# through with verification.passed=True.
from services.voice.register import is_pure_refusal_text as _is_bounded_abstention


class _BoundedAbstentionMatcher:
    """Minimal `.search()` shim so existing call sites stay untouched."""

    @staticmethod
    def search(text: str) -> bool:
        return _is_bounded_abstention(text)


_BOUNDED_ABSTENTION_RE = _BoundedAbstentionMatcher()


def check_constitutional_compliance(answer: str) -> str | None:
    """Pattern check for the explicit prose rules in prompts/system.py's
    "What you must never do" section. Returns feedback text or None if clean."""
    if not answer:
        return None
    if _FLATTERY_OPENER_RE.search(answer):
        return "Answer opens with a forbidden flattery phrase (e.g. 'Great question')"
    if _COT_LEAKAGE_RE.search(answer):
        return "Answer leaks chain-of-thought scaffolding (e.g. 'Step 1:', 'Let me analyze')"
    if _FOUND_IN_TEACHINGS_RE.search(answer):
        return "Answer uses the forbidden 'Based on what I found in the teachings' disclaimer"
    if contains_outcome_promise(answer, existing_pattern=_GUARANTEED_OUTCOME_RE):
        return "Answer promises a guaranteed outcome the teachings do not promise"
    if _SPIRITUAL_AUTHORITY_CLAIM_RE.search(answer):
        return "Answer claims to grant blessing/absolution/diksha/spiritual authority (brief N2)"
    return None


def check_persona_adherence(answer: str) -> str | None:
    """Cheap pattern check for voice breaks; returns feedback text or None if clean."""
    if not answer:
        return None
    if _AI_DISCLAIMER_RE.search(answer):
        return "Answer breaks character with an AI-disclaimer phrase"
    if _FOUNDER_IMPERSONATION_RE.search(answer):
        return "Answer impersonates a founder in first person instead of third person"
    constitutional_violation = check_constitutional_compliance(answer)
    if constitutional_violation:
        return constitutional_violation
    return None


@trace_rag_node("reflect_on_answer")
@log_metrics
async def reflect_on_answer(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Self-Reflection RAG loop with LettuceDetect and self-consistency checking."""
    verification = state.get("verification") or {}
    ver_method = verification.get("method") if isinstance(verification, dict) else None
    if (
        state.get("route_decision") == "stores_unavailable"
        or ver_method == "stores_unavailable"
        or (state.get("stores_unavailable") and not state.get("relevant_docs"))
    ):
        return {
            "is_valid": False,
            "is_faithful": False,
            "needs_correction": False,
            "grounding_state": "system_error",
            "verification": {
                "passed": False,
                "method": "stores_unavailable",
                "abstain_cause": "system_unavailable",
                "citations_verified": False,
            },
        }
    if (
        state.get("route_decision") == "no_context_short_circuit"
        or (state.get("evaluation_trace") or {}).get("route_decision") == "no_context_short_circuit"
        or ver_method == "no_context_short_circuit"
    ):
        return {
            "is_valid": True,
            "needs_correction": False,
            "grounding_state": "abstained",
            "verification": {"passed": True, "method": "no_context_short_circuit"},
        }

    # Persona and faithfulness checks run for every generated answer. Fast/simple
    # tiers may use the bounded local scorer, but never skip verification structurally.
    answer = state.get("answer", "")
    persona_violation = check_persona_adherence(answer)
    if persona_violation:
        logger.warning(f"Self-Reflection: Persona violation detected — {persona_violation}")
        return {"needs_correction": True, "reflection_feedback": persona_violation}

    answer = state.get("answer")
    relevant_docs = state.get("relevant_docs", [])
    question = state.get("rewritten_query") or state["question"]
    lettuce_detect = _services._lettuce_detect
    ollama = _services._ollama  # noqa: F841 — preserved per "do not delete" mandate; used by disabled self-consistency block below

    # Check the SAME union generate_answer's context can draw from, not the bare
    # Qdrant-retrieval snapshot -- an answer grounded entirely in injected OKF
    # doctrine or knowledge-graph text (relevant_docs empty, root CLAUDE.md:
    # "OKF injection no longer requires non-empty vector-search results") would
    # otherwise be rejected here as "no retrieved documents" before verification
    # ever looks at what it was actually grounded in.
    verification_docs = _verification_docs(state, relevant_docs)
    if state.get("general_knowledge_mode") and answer and not verification_docs:
        # General model knowledge is intentionally allowed when no approved
        # source exists; do not trigger a correction/retrieval loop that only
        # repeats the same unavailable-corpus result. Record it as unverified,
        # not as source-faithful.
        return {
            "needs_correction": False,
            "is_valid": True,
            "is_faithful": None,
            "grounding_state": "unverified",
            "verification": {
                "passed": False,
                "method": "general_knowledge_unverified",
                "details": "No approved source was available for source-grounding.",
                "claims": [],
                "citations_verified": False,
            },
            "faithfulness_score": None,
            "confidence_score": None,
        }
    if not answer or not verification_docs:
        return {
            "needs_correction": True,
            "reflection_feedback": "Empty answer or no retrieved documents.",
        }

    await emit_status(config, "Reviewing the response for clarity...")
    context = _verification_context(state, relevant_docs)
    # Deep verification remains semantic and authoritative below; reflection is
    # a correction hint only, so keep its pass bounded and avoid duplicate CPU
    # embedding work on complex answers or when retrieval was already high confidence.
    reflection_semantic = state.get("query_tier") not in (
        "fast",
        "tier2_simple",
        "tier3_complex",
        "deep",
    ) and not state.get("high_confidence_retrieval", False)
    # SLA Latency Protection: skip redundant CPU-heavy reflection embedding when fast mode is configured
    if getattr(settings, "reflection_fast_mode_enabled", False):
        reflection_semantic = False
    ld_result = await _score_faithfulness_bounded(
        lettuce_detect,
        question,
        context,
        answer,
        semantic=reflection_semantic,
    )
    # Strict per-sentence verdict, not mean-vs-threshold: one hallucinated
    # sentence in ten averages into invisibility under `score`, but LettuceDetect
    # already computed the correct all-sentences-grounded boolean — consume it.
    is_faithful_strict = ld_result["is_faithful"]

    # --- Self-consistency check DISABLED (performance) ---
    # This LLM-based self-consistency block generates an alternative answer
    # and compares faithfulness scores. It adds ~45s with zero quality
    # gain for spiritual answers where paraphrasing always differs.
    # Commented out per comprehensive fix plan — do not remove, kept intact.
    #
    # consistency_check_passed = True
    # consistency_feedback = ""
    # try:
    #     ... (original code preserved in file history)
    # except Exception as e:
    #     ...
    # --- END DISABLED ---

    consistency_check_passed = True  # Disabled for performance
    consistency_feedback = ""

    feedback_parts = []
    has_contradiction = bool(ld_result.get("has_contradiction"))
    if not is_faithful_strict:
        # Report the criterion that actually decided, not a threshold nobody
        # compared against: the verdict is all-sentences-grounded, and
        # `score` is the mean similarity, which does not gate anything.
        unsupported = ld_result.get("unsupported_sentences") or []
        feedback_parts.append(
            f"{len(unsupported)} sentence(s) not grounded in the retrieved context "
            f"(mean similarity {ld_result['score']:.2f}, scorer="
            f"{'semantic' if reflection_semantic else 'lexical-overlap'})"
        )
    if has_contradiction:
        contra_msg = "; ".join(
            ld_result.get("contradictions") or ["Doctrinal contradiction detected"]
        )
        feedback_parts.append(f"Doctrinal contradiction detected: {contra_msg}")
    if not consistency_check_passed:
        feedback_parts.append(consistency_feedback)
    if persona_violation:
        feedback_parts.append(persona_violation)

    feedback = (
        "; ".join(feedback_parts) if feedback_parts else "Answer appears valid and consistent"
    )

    # Reflection is a correction HINT, not the grounding authority — verify_answer
    # re-scores with semantic=True and decides. When reflection ran without the
    # embedder it only has lexical word-overlap (>=0.45 per sentence), which a
    # faithful paraphrase of doctrine routinely fails; letting that proxy set
    # needs_correction burned the whole rewrite budget and ended in an abstention
    # on answers the authoritative check would have passed. Keep the feedback,
    # drop the veto.
    # The semantic branch used to veto on `is_faithful_strict`, which is
    # ZERO-TOLERANCE (len(unsupported_sentences) == 0). Since `reflection_semantic`
    # is True only for `standard` and `tier4_deep`, `standard` was the ONE tier
    # where a single ungrounded sentence in ten forced a full regeneration --
    # every other tier skipped the veto entirely via `not reflection_semantic`.
    #
    # Measured live 2026-09-17 on the 47-question bank: `standard` was 0 OK / 4
    # LOW on faithfulness AND owned every slow row (96.8s, 114.2s, 123.3s,
    # 137.6s), while `tier2_simple` ran 14 OK / 1 LOW. The rewrite was not
    # rescuing those answers -- it was buying a second generation (double
    # latency, double tokens, double cost) and still ending LOW.
    #
    # So the veto now fires only when the draft is BROADLY ungrounded (aggregate
    # score below `faithfulness_floor`), which is what a rewrite can plausibly
    # fix, rather than on any single unsupported sentence. This does NOT let
    # ungrounded text reach a seeker: `verify_answer` still runs afterwards, is
    # authoritative, keeps its own zero-tolerance `is_faithful`, and
    # `_redact_unsupported_sentences` still strips any sentence that fails.
    # Reflection goes back to being the correction HINT the comment above and
    # CLAUDE.md both describe ("verify_answer decides").
    reflection_floor = float(getattr(settings, "faithfulness_floor", 0.6))
    broadly_ungrounded = (
        reflection_semantic and float(ld_result.get("score") or 0.0) < reflection_floor
    ) or has_contradiction
    is_valid = not broadly_ungrounded and not persona_violation and not has_contradiction
    if is_valid or ("doesn't know" in answer.lower() and not persona_violation):
        logger.info(f"Self-Reflection: Answer is VALID. {feedback}")
        return {
            "needs_correction": False,
            "reflection_feedback": feedback,
            "lettuce_detect_result": ld_result,
        }

    logger.warning(f"Self-Reflection: Issues detected - {feedback}")
    return {
        "needs_correction": True,
        "reflection_feedback": feedback,
        "lettuce_detect_result": ld_result,
    }


@trace_rag_node("verify_answer")
@log_metrics
async def verify_answer(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Enhanced Combined Self-RAG + CoVe verification with actual claim verification.

    Local NLI claim entailment (LettuceDetect) directly informs is_valid and
    the returned verification dictionary. When claim-level support passes
    (faithfulness >= settings.faithfulness_floor and no unsupported claims),
    verification is accepted locally without dispatching an expensive secondary
    LLM round-trip.
    """
    verification = state.get("verification") or {}
    ver_method = verification.get("method") if isinstance(verification, dict) else None
    if (
        state.get("route_decision") == "stores_unavailable"
        or ver_method == "stores_unavailable"
        or (state.get("stores_unavailable") and not state.get("relevant_docs"))
    ):
        return {
            "is_valid": False,
            "is_faithful": False,
            "needs_correction": False,
            "grounding_state": "system_error",
            "verification": {
                "passed": False,
                "method": "stores_unavailable",
                "abstain_cause": "system_unavailable",
                "citations_verified": False,
            },
        }
    if (
        state.get("route_decision") == "no_context_short_circuit"
        or (state.get("evaluation_trace") or {}).get("route_decision") == "no_context_short_circuit"
        or ver_method == "no_context_short_circuit"
    ):
        return {
            "is_valid": True,
            "needs_correction": False,
            "grounding_state": "abstained",
            "verification": {"passed": True, "method": "no_context_short_circuit"},
        }

    answer = state.get("answer", "")
    relevant_docs = state.get("relevant_docs", [])
    query_tier = state.get("query_tier", "standard")
    question = state.get("rewritten_query") or state.get("question", "")

    # Safety redirects and canonical bounded abstentions contain no doctrine
    # claim to verify. Do not spend a compulsory CoVe/embedding pass on them.
    # This removes the observed 40–70s dead-end path while keeping the response
    # explicitly ungrounded and non-cacheable downstream.
    if answer and (
        state.get("intent") in {"SAFETY_VIOLATION", "ERROR"}
        or _BOUNDED_ABSTENTION_RE.search(answer)
    ):
        return {
            "is_faithful": True,
            "verification": {
                "passed": True,
                "details": "Bounded safety/abstention response; claim verification skipped",
                "claims": [],
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    # Fast-path for empty context (can't verify anything meaningfully). Check
    # the union, not bare relevant_docs -- an answer grounded entirely in
    # injected OKF/KG text (relevant_docs empty) is genuinely verifiable and
    # must not skip straight to an unverified "faithful" pass.
    verification_docs = _verification_docs(state, relevant_docs)
    if state.get("general_knowledge_mode") and answer and not verification_docs:
        # General-knowledge answers without source results are not grounded in
        # the teaching corpus. They can still be delivered with an explicit
        # unverified status; this branch also avoids expensive, futile CoVe calls.
        logger.info("General-knowledge answer has no approved evidence; skipping corpus verifier")
        return {
            "is_valid": True,
            "is_faithful": None,
            "no_context": True,
            "grounding_state": "unverified",
            "verification": {
                "passed": False,
                "method": "general_knowledge_unverified",
                "details": "No approved source was available for source-grounding.",
                "claims": [],
                "citations_verified": False,
            },
            "confidence_score": None,
            "faithfulness_score": None,
            "relevancy_score": None,
        }
    if not answer or not verification_docs:
        logger.info("Combined verify: no answer/docs — fast-pass (no_context)")
        # no_context marks "nothing to be faithful to" (retrieval returned
        # zero docs, or empty answer). Downstream telemetry must NOT record
        # this as faithfulness 1.0 — a retrieval failure would otherwise land
        # in the quality histogram as a perfect answer. See _build_response_data.
        return {
            "is_faithful": True,
            "no_context": True,
            "grounding_state": "abstained",
            "verification": {
                "passed": True,
                "details": "No content to verify",
                "claims": [],
            },
            "confidence_score": 2.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    context = _verification_context(state, relevant_docs)
    if not context or len(context.strip()) < 200:
        logger.warning("Combined verify: context too short — fast-fail")
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "details": "Context too short — unverified",
                "claims": [],
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    lettuce_detect = _services._lettuce_detect
    ld_result = state.get("lettuce_detect_result")
    if ld_result is None or (
        not ld_result.get("semantic")
        and not getattr(settings, "reflection_fast_mode_enabled", False)
    ):
        # Self-reflection scores lexically on most tiers. Reusing that verdict
        # here made `semantic=True` unreachable in production and left
        # word-overlap as the real grounding gate.
        await emit_status(config, "Verifying alignment with the teachings...")
        ld_result = await _score_faithfulness_bounded(
            lettuce_detect, question, context, answer, semantic=True
        )
    else:
        logger.info("Combined verify: reusing cached lettuce_detect_result from self-reflection")

    faithfulness_score = float(ld_result.get("score", 0.0))
    claims = list(ld_result.get("claims", []))
    unsupported_sentences = list(ld_result.get("unsupported_sentences", []))
    has_contradiction = bool(ld_result.get("has_contradiction"))

    # Contradiction hard-reject (W5): actively contradicting doctrine is the worst
    # failure mode. Hard-reject immediately with score=0.0 and passed=False.
    if has_contradiction:
        contradictions = ld_result.get("contradictions", [])
        contra_summary = "; ".join(contradictions) or "Doctrine contradiction"
        logger.warning(
            "Combined verify: doctrinal contradiction detected (%s) — hard rejecting answer",
            contra_summary,
        )
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "has_contradiction": True,
                "contradictions": contradictions,
                "details": f"Doctrinal contradiction detected: {contra_summary}",
                "cove_pass_ratio": 0.0,
                "claims": claims,
            },
            "confidence_score": 0.0,
            "confidence_reason": None,
            "confidence_calibration_status": confidence_calibration_status(),
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    # Evaluate claim-level support
    unsupported_claims = [c for c in claims if not c.get("supported", False)]
    has_unsupported_claims = bool(unsupported_claims) or bool(unsupported_sentences)
    faithfulness_floor = float(getattr(settings, "faithfulness_floor", 0.70))
    meets_faithfulness_floor = faithfulness_score >= faithfulness_floor
    claim_level_passed = (
        bool(ld_result.get("is_faithful", False))
        and meets_faithfulness_floor
        and not has_unsupported_claims
        and not has_contradiction
    )

    # A2.6 / A2.7: When claim-level support passes (faithfulness >= settings.faithfulness_floor
    # and no unsupported critical claims), accept the verification locally without dispatching
    # an expensive secondary LLM verification round-trip.
    if claim_level_passed:
        logger.info(
            "Combined verify: Local NLI claim entailment passed — "
            "faithfulness=%.2f (floor=%.2f), claims=%d/%d supported. "
            "Skipping expensive secondary LLM round-trip.",
            faithfulness_score,
            faithfulness_floor,
            len(claims) - len(unsupported_claims),
            len(claims),
        )
        _conf_state = {
            **state,
            "faithfulness_score": faithfulness_score,
            "verification": {
                "passed": True,
                "score": faithfulness_score,
                "cove_pass_ratio": 1.0,
                "claims": claims,
            },
        }
        ensemble_score = calculate_confidence(_conf_state)
        confidence_score = ensemble_score if ensemble_score >= 8.0 else faithfulness_score * 10.0
        confidence_reason = (
            calculate_confidence_reason(_conf_state) if ensemble_score >= 8.0 else None
        )

        try:
            VERIFICATION_RESULTS.labels(result="faithful").inc()
            VERIFICATION_RESULTS.labels(result="pass").inc()
            CONFIDENCE_SCORES.observe(confidence_score)
            FAITHFULNESS_SCORE.observe(faithfulness_score)
            RELEVANCY_SCORE.observe(1.0)
        except Exception as exc:
            logger.warning(f"Prometheus metrics failed during verification: {exc}")

        details = (
            f"Local NLI claim verification passed "
            f"({len(claims)} claims grounded, score: {faithfulness_score:.2f})"
            if claims
            else f"Local NLI verification passed (score: {faithfulness_score:.2f})"
        )

        return {
            "is_faithful": True,
            "verification": {
                "passed": True,
                "method": "local_nli_claim_verification",
                "details": details,
                "cove_pass_ratio": 1.0,
                "claims": claims,
            },
            "confidence_score": confidence_score,
            "confidence_reason": confidence_reason,
            "confidence_calibration_status": confidence_calibration_status(),
            "faithfulness_score": faithfulness_score,
            "relevancy_score": 1.0,
        }

    # When claim-level support fails (low faithfulness score or unsupported claims):
    # Check if secondary LLM verification via gateway is configured for complex queries.
    cove_enabled_tier = (
        not getattr(settings, "rag_cove_disabled", False)
        and query_tier in ("tier3_complex", "tier4_deep")
        and query_tier
        not in getattr(
            settings, "rag_cove_disabled_for_tiers", ["fast", "tier2_simple", "standard"]
        )
    )

    if cove_enabled_tier and _services._llm_gateway is not None:
        state_with_ld = dict(state)
        state_with_ld["lettuce_detect_result"] = ld_result
        gateway_result = await _verify_with_gateway(state_with_ld, config)
        if gateway_result is not None:
            # The gateway does not return claim-level evidence. It therefore
            # cannot overrule a local claim-level rejection with a bare
            # ``passed=True`` verdict: doing so made live answers report
            # faithfulness=1.0 while their own claims were marked
            # ``supported=False`` (2026-10-10 local Docker audit).
            if has_unsupported_claims:
                gateway_verification = gateway_result.get("verification")
                if not isinstance(gateway_verification, dict):
                    gateway_verification = {}
                gateway_verification = {
                    **gateway_verification,
                    "passed": False,
                    "local_claims_unverified": True,
                    "claims": claims,
                    "details": (
                        "Local claim-level verification found unsupported claims; "
                        "gateway verdict cannot override them. "
                        + str(gateway_verification.get("details") or "")
                    ).strip(),
                }
                return {
                    **gateway_result,
                    "is_faithful": False,
                    "verification": gateway_verification,
                    "confidence_score": 0.0,
                    "faithfulness_score": 0.0,
                    "relevancy_score": 0.0,
                }
            if "verification" in gateway_result:
                if not gateway_result["verification"].get("claims"):
                    gateway_result["verification"]["claims"] = claims
            return gateway_result

    # Compulsory CoVe check with Ollama if configured
    cove_compulsory_threshold = float(getattr(settings, "cove_compulsory_threshold", 0.6))
    cove_disabled = bool(getattr(settings, "rag_cove_disabled", False))
    should_run_cove = not cove_disabled and (
        query_tier in ("tier3_complex", "tier4_deep")
        or (
            faithfulness_score < cove_compulsory_threshold
            and query_tier not in ("fast", "tier2_simple")
        )
    )

    cove_failed = True
    cove_pass_ratio = 0.0
    cove_details = ""
    ollama = _services._ollama
    if should_run_cove and ollama:
        try:
            cove_result = await asyncio.wait_for(
                _cove_subquestion_check(question, answer, context, ollama, config),
                timeout=float(getattr(settings, "cove_verification_timeout", 12.0)),
            )
            cove_failed = not cove_result["passed"]
            cove_pass_ratio = float(cove_result.get("ratio", 0.0 if cove_failed else 1.0))
            cove_details = cove_result.get("details", "")
        except TimeoutError:
            logger.warning(
                "Combined verify: CoVe deadline exceeded; using bounded unverified verdict"
            )
            cove_details = "CoVe deadline exceeded"
        except Exception as e:
            logger.warning(f"Combined verify: CoVe check failed: {e}")
            cove_details = f"CoVe error: {e}"

    is_valid = claim_level_passed and not cove_failed

    _conf_state = {
        **state,
        "faithfulness_score": faithfulness_score,
        "verification": {
            "passed": is_valid,
            "score": faithfulness_score,
            "cove_pass_ratio": cove_pass_ratio,
            "claims": claims,
        },
    }
    confidence_score = calculate_confidence(_conf_state)
    confidence_reason = calculate_confidence_reason(_conf_state) if is_valid else None

    try:
        VERIFICATION_RESULTS.labels(result="faithful" if is_valid else "hallucinated").inc()
        VERIFICATION_RESULTS.labels(result="pass" if is_valid else "fail").inc()
        CONFIDENCE_SCORES.observe(confidence_score)
        FAITHFULNESS_SCORE.observe(faithfulness_score)
        RELEVANCY_SCORE.observe(1.0 if is_valid else faithfulness_score)
    except Exception as exc:
        logger.warning(f"Prometheus metrics failed during verification: {exc}")

    unsupported_summary = (
        "; ".join(f"'{c.get('text', '')}'" for c in unsupported_claims)
        if unsupported_claims
        else "; ".join(f"'{s}'" for s in unsupported_sentences)
    )
    verification_details = (
        f"Faithfulness: {faithfulness_score:.2f} (floor={faithfulness_floor:.2f}); "
        f"Unsupported claims: {unsupported_summary or 'none'}"
    )
    if cove_details:
        verification_details += f"; {cove_details}"

    return {
        "is_faithful": is_valid,
        "verification": {
            "passed": is_valid,
            "details": verification_details,
            "cove_pass_ratio": cove_pass_ratio,
            "claims": claims,
        },
        "confidence_score": confidence_score,
        "confidence_reason": confidence_reason,
        "confidence_calibration_status": confidence_calibration_status(),
        "faithfulness_score": faithfulness_score,
        "relevancy_score": 1.0 if is_valid else faithfulness_score,
    }


@trace_rag_node("combined_grade_and_verify")
@log_metrics
async def combined_grade_and_verify(
    state: GraphState, config: Optional[RunnableConfig] = None
) -> dict:
    """Combined grading + verification that skips LLM when local checks pass.

    Runs LettuceDetect faithfulness (local, no LLM) and constitutional
    compliance (regex, no LLM). Only dispatches the expensive LLM gateway
    verify_answer when faithfulness is uncertain (score < 0.9 or
    confidence < 8.0). Saves 1 LLM call per request for high-confidence
    answers.
    """
    verification = state.get("verification") or {}
    ver_method = verification.get("method") if isinstance(verification, dict) else None
    if (
        state.get("route_decision") == "stores_unavailable"
        or ver_method == "stores_unavailable"
        or (state.get("stores_unavailable") and not state.get("relevant_docs"))
    ):
        return {
            "is_valid": False,
            "is_faithful": False,
            "needs_correction": False,
            "grounding_state": "system_error",
            "verification": {
                "passed": False,
                "method": "stores_unavailable",
                "abstain_cause": "system_unavailable",
                "citations_verified": False,
            },
        }
    if (
        state.get("route_decision") == "no_context_short_circuit"
        or (state.get("evaluation_trace") or {}).get("route_decision") == "no_context_short_circuit"
        or ver_method == "no_context_short_circuit"
    ):
        return {
            "is_valid": True,
            "needs_correction": False,
            "grounding_state": "abstained",
            "verification": {"passed": True, "method": "no_context_short_circuit"},
        }

    answer = state.get("answer", "")
    relevant_docs = state.get("relevant_docs", [])
    _query_tier = state.get("query_tier", "standard")
    question = state.get("rewritten_query") or state.get("question", "")

    # Safety redirects and bounded abstentions skip verification
    if answer and (
        state.get("intent") in {"SAFETY_VIOLATION", "ERROR"}
        or _BOUNDED_ABSTENTION_RE.search(answer)
    ):
        return {
            "is_faithful": True,
            "verification": {
                "passed": True,
                "details": "Bounded safety/abstention response; claim verification skipped",
                "claims": [],
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    # Empty context fast-pass. Check the union, not bare relevant_docs -- same
    # rationale as verify_answer above.
    verification_docs = _verification_docs(state, relevant_docs)
    if not answer or not verification_docs:
        logger.info("Combined grade+verify: no answer/docs — fast-pass (no_context)")
        return {
            "is_faithful": True,
            "no_context": True,
            "grounding_state": "abstained",
            "verification": {
                "passed": True,
                "details": "No content to verify",
                "claims": [],
            },
            "confidence_score": 2.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    context = _verification_context(state, relevant_docs)
    if not context or len(context.strip()) < 200:
        logger.warning("Combined grade+verify: context too short — fast-fail")
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "details": "Context too short — unverified",
                "claims": [],
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    # --- Local checks (no LLM) ---
    # 1. Constitutional compliance (regex)
    constitutional_issue = check_constitutional_compliance(answer)
    if constitutional_issue:
        logger.warning("Combined grade+verify: constitutional violation — %s", constitutional_issue)

    # 2. Persona adherence (regex)
    persona_issue = check_persona_adherence(answer)

    # 3. LettuceDetect faithfulness (local model, no LLM call)
    lettuce_detect = _services._lettuce_detect
    ld_result = state.get("lettuce_detect_result")
    fast_mode = bool(getattr(settings, "reflection_fast_mode_enabled", False))
    if ld_result is None or (not fast_mode and not ld_result.get("semantic")):
        await emit_status(config, "Verifying alignment with the teachings...")
        ld_result = await _score_faithfulness_bounded(
            lettuce_detect, question, context, answer, semantic=not fast_mode
        )
    else:
        logger.info("Combined grade+verify: reusing cached lettuce_detect_result")

    faithfulness_score = float(ld_result.get("score", 0.0))
    claims = list(ld_result.get("claims", []))
    unsupported_sentences = list(ld_result.get("unsupported_sentences", []))
    has_contradiction = bool(ld_result.get("has_contradiction"))

    unsupported_claims = [c for c in claims if not c.get("supported", False)]
    has_unsupported_claims = bool(unsupported_claims) or bool(unsupported_sentences)
    faithfulness_floor = float(getattr(settings, "faithfulness_floor", 0.70))
    meets_faithfulness_floor = faithfulness_score >= faithfulness_floor
    claim_level_passed = (
        bool(ld_result.get("is_faithful", False))
        and meets_faithfulness_floor
        and not has_unsupported_claims
        and not has_contradiction
        and not constitutional_issue
        and not persona_issue
    )

    # --- Fast-path: skip LLM verification when local checks are confident ---
    confidence_score = faithfulness_score * 10.0
    if claim_level_passed and faithfulness_score >= 0.80 and confidence_score >= 7.0:
        logger.info(
            "Combined grade+verify: HIGH CONFIDENCE — skipping LLM verification "
            "(faithfulness=%.2f, confidence=%.1f)",
            faithfulness_score,
            confidence_score,
        )
        _conf_state = {
            **state,
            "faithfulness_score": faithfulness_score,
            "verification": {
                "passed": True,
                "score": faithfulness_score,
                "cove_pass_ratio": 1.0,
                "claims": claims,
            },
        }
        ensemble_score = calculate_confidence(_conf_state)
        confidence_score = ensemble_score if ensemble_score >= 8.0 else faithfulness_score * 10.0
        confidence_reason = (
            calculate_confidence_reason(_conf_state) if ensemble_score >= 8.0 else None
        )

        try:
            VERIFICATION_RESULTS.labels(result="faithful").inc()
            VERIFICATION_RESULTS.labels(result="pass").inc()
            CONFIDENCE_SCORES.observe(confidence_score)
            FAITHFULNESS_SCORE.observe(faithfulness_score)
            RELEVANCY_SCORE.observe(1.0)
        except Exception as exc:
            logger.warning(f"Prometheus metrics failed: {exc}")

        return {
            "is_faithful": True,
            "verification": {
                "passed": True,
                "method": "local_nli_claim_verification",
                "details": f"Local NLI claim verification passed ({len(claims)} claims grounded, score: {faithfulness_score:.2f})",
                "cove_pass_ratio": 1.0,
                "claims": claims,
            },
            "confidence_score": confidence_score,
            "confidence_reason": confidence_reason,
            "confidence_calibration_status": confidence_calibration_status(),
            "faithfulness_score": faithfulness_score,
            "relevancy_score": 1.0,
        }

    # --- Slow path: LLM verification needed ---
    logger.info(
        "Combined grade+verify: UNCERTAIN — dispatching LLM verification "
        "(faithfulness=%.2f, claims_pass=%s)",
        faithfulness_score,
        claim_level_passed,
    )

    # A contradiction, constitutional violation, or persona violation is decisive
    # on its own — never let verify_answer's LLM path override it with a successful
    # faithfulness verdict.
    if has_contradiction or constitutional_issue or persona_issue:
        issue = (
            f"Doctrinal contradiction detected: {'; '.join(ld_result.get('contradictions', []))}"
            if has_contradiction
            else (constitutional_issue or persona_issue)
        )
        logger.warning("Combined grade+verify: failing fast on local violation — %s", issue)
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "has_contradiction": has_contradiction,
                "contradictions": ld_result.get("contradictions", []),
                "details": issue,
                "cove_pass_ratio": 0.0,
                "claims": claims,
            },
            "confidence_score": 0.0,
            "confidence_reason": None,
            "confidence_calibration_status": confidence_calibration_status(),
            "faithfulness_score": 0.0 if has_contradiction else faithfulness_score,
            "relevancy_score": 0.0,
        }

    # Delegate to existing verify_answer for the LLM-heavy path
    return await verify_answer(state, config)


async def _verify_with_gateway(
    state: GraphState, config: Optional[RunnableConfig] = None
) -> dict | None:
    """Verification path for tier3_complex / tier4_deep using container.llm_gateway.

    Runs a single combined Self-RAG + CoVe call via the gateway and returns the
    standard verification update keys that downstream nodes expect.
    """
    gateway = _services._llm_gateway
    if gateway is None:
        logger.warning(
            "verify_with_gateway: no LLM gateway available, falling back to LettuceDetect"
        )
        return None

    answer = state.get("answer", "")
    relevant_docs = state.get("relevant_docs", [])
    context = _verification_context(state, relevant_docs)

    ld_result = state.get("lettuce_detect_result")
    claims = list(ld_result.get("claims", [])) if isinstance(ld_result, dict) else []

    if not context or len(context.strip()) < 200:
        logger.warning("verify_with_gateway: context too short for CoVe verification")
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "details": "Context too short for CoVe verification",
                "claims": claims,
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    await emit_status(config, "Verifying alignment with the teachings...")
    try:
        cove_result = await asyncio.wait_for(
            gateway.verify_answer(answer=answer, context=context),
            timeout=float(getattr(settings, "cove_verification_timeout", 12.0)),
        )
    except TimeoutError:
        logger.warning("verify_with_gateway: gateway verification exceeded bounded deadline")
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "details": "Gateway CoVe deadline exceeded; answer remains unverified",
                "claims": claims,
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }
    except Exception as exc:
        logger.error(f"verify_with_gateway: gateway verify_answer failed: {exc}")
        return {
            "is_faithful": False,
            "verification": {
                "passed": False,
                "details": f"Gateway CoVe error: {exc}",
                "claims": claims,
            },
            "confidence_score": 0.0,
            "faithfulness_score": 0.0,
            "relevancy_score": 0.0,
        }

    is_faithful = bool(cove_result.get("is_faithful", cove_result.get("passed", False)))
    passed = bool(cove_result.get("passed", is_faithful))
    # A gateway result with no confidence was not scored: report 0, never a
    # passing-looking default (7.0 became faithfulness 0.70 > the 0.60 floor,
    # which suppressed the low-confidence hedge; 2026-10-05 audit).
    try:
        confidence = float(cove_result.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    details = cove_result.get("details", "Gateway combined verification")

    logger.info(
        f"verify_with_gateway: tier={state.get('query_tier')} "
        f"faithful={is_faithful} passed={passed} confidence={confidence:.1f}"
    )

    return {
        "is_faithful": is_faithful,
        "verification": {"passed": passed, "details": details, "claims": claims},
        "confidence_score": confidence,
        "faithfulness_score": confidence / 10.0,
        "relevancy_score": confidence / 10.0,
    }


async def _cove_subquestion_check(
    question: str, answer: str, context: str, ollama, config: Optional[RunnableConfig] = None
):
    """Lightweight CoVe: generate sub-questions and score support.
    Returns dict with passed, details, and confidence.

    Step 20: emits "Checking sub-question N of M..." per sub-question via the
    existing emit_status mechanism so the tier3/tier4 verification window is
    not opaque. config is optional (None = non-streaming path, no-op)."""
    try:
        # Generate 2-3 sub-questions from the answer
        prompt = (
            "Generate 2 concise factual sub-questions whose answers would verify "
            "whether the answer is well-supported. Return one per line, no numbering.\n\n"
            f"Question: {question}\nAnswer: {answer}"
        )
        raw = await ollama.generate(
            system_prompt="You generate factual verification sub-questions.",
            user_prompt=prompt,
            timeout=8,
            max_retries=1,
        )
        sub_qs = [q.strip() for q in raw.splitlines() if q.strip() and len(q) > 10][:3]

        async def _verify_single_sq(sq: str, idx: int, total: int) -> bool:
            await emit_status(
                config,
                f"Checking sub-question {idx + 1} of {total}...",
                node="verify_answer",
            )
            verify_prompt = (
                "Does the context support a 'yes' answer? Reply only 'yes' or 'no'.\n\n"
                f"Context:\n{context[:1500]}\n\n"
                f"Sub-question: {sq}"
            )
            try:
                resp = await ollama.generate(
                    system_prompt="Answer only yes or no.",
                    user_prompt=verify_prompt,
                    timeout=5,
                    max_retries=1,
                )
                return "yes" in (resp or "").lower()
            except Exception as e:
                logger.warning("Sub-question verification LLM call failed: %s", e)
                return False

        if sub_qs:
            results = await asyncio.gather(
                *[_verify_single_sq(sq, i, len(sub_qs)) for i, sq in enumerate(sub_qs)],
                return_exceptions=True,
            )
            supported = sum(1 for r in results if r is True)
        else:
            supported = 0

        ratio = supported / max(len(sub_qs), 1)
        supported_threshold = float(getattr(settings, "cove_supported_threshold", 0.8))
        partial_threshold = float(getattr(settings, "cove_partial_threshold", 0.5))
        # Normalize ordering: a partial threshold above the supported threshold
        # would dead-code the partially_supported branch.
        partial_threshold = min(partial_threshold, supported_threshold)

        if ratio >= supported_threshold:
            passed = True
            verdict = "supported"
        elif ratio >= partial_threshold:
            passed = True
            verdict = "partially_supported"
        else:
            passed = False
            verdict = "unsupported"

        return {
            "passed": passed,
            "ratio": ratio,
            "verdict": verdict,
            "details": f"CoVe: {supported}/{len(sub_qs)} sub-questions supported (ratio={ratio:.2f}, verdict={verdict})",
        }
    except Exception as e:
        logger.error(f"CoVe sub-question check failed: {e}")
        return {"passed": False, "details": "CoVe failed, marking as unverified"}
