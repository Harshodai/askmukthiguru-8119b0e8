"""Deterministic first-class epistemic category classification for chat responses and citations.

Maps response routing, grounding state, and citation metadata onto the canonical
``EpistemicCategory`` vocabulary (``domain.evidence_contract.EpistemicCategory``)
without LLM calls or answer-body mutation.
"""

from __future__ import annotations

from typing import Any

from domain.evidence_contract import EpistemicCategory

_VALID_EPISTEMIC_CATEGORIES = frozenset(cat.value for cat in EpistemicCategory)


def normalize_epistemic_category(value: Any) -> str | None:
    """Return a canonical EpistemicCategory string when valid, else None."""
    if isinstance(value, EpistemicCategory):
        return value.value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _VALID_EPISTEMIC_CATEGORIES:
            return normalized
    return None


def _is_verified_verbatim_citation(citation: dict[str, Any]) -> bool:
    """Return True when a citation represents a verified verbatim passage."""
    if citation.get("personalized_for") is True or citation.get("personalizedFor") is True:
        return False
    if citation.get("is_verbatim") is True:
        return True
    verbatim_text = str(citation.get("verbatim_text") or "").strip()
    if not verbatim_text:
        return False
    return bool(
        citation.get("speaker_verified") is True
        or citation.get("rights_cleared") is True
        or citation.get("evidence_id")
        or citation.get("chunk_provenance") == "verbatim_speech"
        or citation.get("transcript_hash")
        or citation.get("source_text_hash")
    )


def classify_citation_epistemic_category(citation: dict[str, Any]) -> str:
    """Classify a single citation dict into a canonical EpistemicCategory value."""
    explicit = normalize_epistemic_category(citation.get("epistemic_category"))
    if explicit is not None:
        return explicit
    if citation.get("personalized_for") is True or citation.get("personalizedFor") is True:
        return EpistemicCategory.PARAPHRASE.value
    if citation.get("is_verified_correction") is True:
        return EpistemicCategory.VERIFIED_CORRECTION.value
    if _is_verified_verbatim_citation(citation):
        return EpistemicCategory.VERBATIM_EVIDENCE.value
    return EpistemicCategory.PARAPHRASE.value


def tag_citations_epistemic_category(
    citations: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Return copies of citation dicts with first-class ``epistemic_category`` set."""
    if not citations:
        return []
    tagged: list[dict[str, Any]] = []
    for item in citations:
        if not isinstance(item, dict):
            continue
        tagged.append(
            {
                **item,
                "epistemic_category": classify_citation_epistemic_category(item),
            }
        )
    return tagged


def classify_chat_epistemic_category(
    *,
    grounding_state: str | None = None,
    route_decision: str | None = None,
    route_metadata: dict[str, Any] | None = None,
    citations: list[dict[str, Any]] | None = None,
    citations_verified: bool | None = None,
    verification: dict[str, Any] | None = None,
    blocked: bool = False,
) -> str | None:
    """Classify a chat turn into a canonical ``EpistemicCategory`` value or ``None``.

    Invariants:
    - Abstentions, safety redirects, system errors, and blocked turns return ``None``.
    - LLM-generated prose (general / RAG / synthesis) NEVER returns ``verbatim_evidence``.
    - Only verified verbatim first-person clip responses return ``verbatim_evidence``
      (or ``verified_correction`` when citations carry corrected releases).
    """
    gs = str(grounding_state or "").strip().lower()
    rd = str(route_decision or "").strip().lower()
    meta = route_metadata if isinstance(route_metadata, dict) else {}
    ver = verification if isinstance(verification, dict) else {}
    dict_citations = [c for c in (citations or []) if isinstance(c, dict)]

    if (
        blocked
        or gs in {"abstained", "safety_redirect", "system_error"}
        or rd == "first_person_abstain"
    ):
        return None

    if gs in {
        "bounded_hypothetical",
        "capability_answer",
        "provenance_boundary",
        "response_format_capability",
        "unverified",
    }:
        return EpistemicCategory.INTERPRETATION.value

    has_verified_cits = bool(dict_citations) and (
        citations_verified is True
        or ver.get("citations_verified") is True
        or ver.get("passed") is True
    )
    fp_served = meta.get("fp_served") is True
    is_fp_route = fp_served or (
        rd.startswith("first_person") and rd != "first_person_abstain" and has_verified_cits
    )
    if is_fp_route and dict_citations:
        citation_cats = [classify_citation_epistemic_category(c) for c in dict_citations]
        if citation_cats and all(
            cat == EpistemicCategory.VERIFIED_CORRECTION.value for cat in citation_cats
        ):
            return EpistemicCategory.VERIFIED_CORRECTION.value
        return EpistemicCategory.VERBATIM_EVIDENCE.value

    if rd == "meditation":
        return EpistemicCategory.APPLICATION.value

    if has_verified_cits:
        if meta.get("personalized") is True or any(
            c.get("personalized_for") is True or c.get("personalizedFor") is True
            for c in dict_citations
        ):
            return EpistemicCategory.APPLICATION.value
        distinct_sources = {
            str(
                c.get("source_id")
                or c.get("videoId")
                or c.get("video_id")
                or c.get("url")
                or c.get("source_url")
                or ""
            )
            for c in dict_citations
        } - {""}
        distinct_passages = {
            str(c.get("evidence_id") or c.get("content_hash") or c.get("url") or "")
            for c in dict_citations
        } - {""}
        if len(distinct_sources) >= 2 or len(distinct_passages) >= 2 or len(dict_citations) >= 2:
            return EpistemicCategory.SYNTHESIS.value
        return EpistemicCategory.PARAPHRASE.value

    if dict_citations or gs == "grounded":
        return EpistemicCategory.INTERPRETATION.value

    return None
