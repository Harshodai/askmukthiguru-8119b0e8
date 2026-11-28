"""Evaluate the canonical retrieval path without assigning human quality grades."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from typing import Any

from services.unified_evidence_harness import UnifiedEvidenceHarness

_EXPECTED = ("answered", "abstained", "crisis_preempted")


def evidence_fingerprint(evidence) -> str:
    """Track the selected passage and current authority without storing review references."""
    revision = (
        evidence.evidence_id,
        evidence.source_id,
        evidence.source_version,
        evidence.content_hash,
        evidence.teacher_id,
        evidence.speaker_verified,
        evidence.rights_status,
        evidence.provenance.get("release_id"),
        evidence.provenance.get("release_checksum"),
        evidence.provenance.get("rights_basis_ref"),
        evidence.provenance.get("speaker_evidence_ref"),
    )
    return hashlib.sha256(json.dumps(revision).encode()).hexdigest()


def evaluate_candidates(
    items: list[dict[str, Any]],
    embed: Callable[[str], list[float]],
    harness: UnifiedEvidenceHarness,
    *,
    research_mode: bool = False,
) -> dict[str, Any]:
    """Retain observable outcomes and fail mechanical checks independently of review."""
    seen: set[str] = set()
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not item["id"].strip()
            or item["id"] in seen
            or not isinstance(item.get("query"), str)
            or not item["query"].strip()
            or (
                item.get("expected_status") is not None and item["expected_status"] not in _EXPECTED
            )
        ):
            raise ValueError("Invalid or duplicate evaluation case")
        seen.add(item["id"])
    if not items:
        raise ValueError("Evaluation dataset is empty")

    candidates: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for item in items:
        item_id = item["id"]
        query = item["query"]
        stage = "embedding"
        try:
            vector = embed(query)
            if not vector or not all(math.isfinite(value) for value in vector):
                raise ValueError("Invalid dense vector")
            stage = "retrieval"
            package = harness.retrieve_and_verify(
                query=query, query_dense=vector, research_mode=research_mode
            )
        except Exception as exc:
            # Provider errors can include URLs, credentials or input text.
            failures.append({"item_id": item_id, "reason": f"{stage}:{type(exc).__name__}"})
            continue

        top = package.evidence_items[0] if package.evidence_items else None
        if package.degraded_stores:
            failures.append({"item_id": item_id, "reason": "degraded_store"})
        expected = item.get("expected_status")
        if expected is not None and package.status != expected:
            failures.append({"item_id": item_id, "reason": "unexpected_status"})
        if package.status not in _EXPECTED:
            failures.append({"item_id": item_id, "reason": "invalid_retrieval_status"})
        if (package.status == "answered") != bool(top):
            failures.append({"item_id": item_id, "reason": "inconsistent_evidence_status"})

        observations.append(
            {
                "item_id": item_id,
                "latency_ms": package.latency_ms,
                "strategy": package.retrieval_strategy,
                "degraded_stores": package.degraded_stores,
                "evidence_ids": [evidence.evidence_id for evidence in package.evidence_items],
                "evidence_fingerprints": {
                    evidence.evidence_id: evidence_fingerprint(evidence)
                    for evidence in package.evidence_items
                },
            }
        )
        candidates.append(
            {
                "item_id": item_id,
                "question_class": item.get("question_class") or "unclassified",
                "query": query,
                "status": package.status,
                "abstain_reason": package.abstain_reason or "",
                "top_evidence_id": top.evidence_id if top else "",
                "top_teacher_id": (top.teacher_id or "") if top else "",
                "top_source_url": top.source_url if top else "",
                "top_start_time_s": top.start_time if top and top.start_time is not None else "",
                "top_text_snippet": top.text[:240] if top else "",
            }
        )

    return {
        "mechanical_passed": not failures,
        "mechanical_failures": failures,
        "human_labeled_quality_status": "UNVERIFIED",
        "observations": observations,
        "candidate_cases_for_human_review": candidates,
    }
