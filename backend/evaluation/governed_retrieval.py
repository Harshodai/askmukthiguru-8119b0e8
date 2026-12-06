"""Evaluate the canonical retrieval path without assigning human quality grades."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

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
    enforce_expected_status: bool = True,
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
        if enforce_expected_status and expected is not None and package.status != expected:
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


def evaluate_vector_vs_graph_ablation(
    items: list[dict[str, Any]],
    embed: Callable[[str], list[float]],
    harness: UnifiedEvidenceHarness,
    *,
    research_mode: bool = False,
) -> dict[str, Any]:
    """Compare vector-only retrieval against the configured multi-store harness.

    Builds a vector-only UnifiedEvidenceHarness copying ``harness._qdrant`` and
    canonical resolver/config fields with ``memgraph_adapter=None`` and
    ``okf_adapter=None`` so corpus contribution from graph/OKF lanes can be
    measured without altering state.
    """
    qdrant_adapter = getattr(harness, "_qdrant", getattr(harness, "qdrant_adapter", None))
    resolve_candidates = getattr(
        harness, "_resolve_candidates", getattr(harness, "resolve_candidates", None)
    )
    config = getattr(harness, "_config", getattr(harness, "config", None))
    vector_harness = UnifiedEvidenceHarness(
        qdrant_adapter=qdrant_adapter,
        memgraph_adapter=None,
        okf_adapter=None,
        registry=getattr(harness, "_registry", None),
        resolve_candidates=resolve_candidates,
        semantic_engine=getattr(harness, "_semantic", None),
        claim_verifier=getattr(harness, "_verifier", None),
        rerank_fn=getattr(harness, "_rerank_fn", None),
        config=replace(config or HarnessConfig(), vector_only=True),
    )
    # A paired ablation must vary the retrieval stores, not the query vector.
    # Reusing successful embeddings also avoids running an expensive encoder
    # twice per query. Cache failures too, so both arms record the same outcome.
    embeddings: dict[str, tuple[bool, Any]] = {}

    def embed_once(query: str) -> list[float]:
        if query not in embeddings:
            try:
                embeddings[query] = (True, embed(query))
            except Exception as exc:
                embeddings[query] = (False, exc)
        succeeded, value = embeddings[query]
        if not succeeded:
            raise value
        return list(value)

    vector_report = evaluate_candidates(
        items,
        embed_once,
        vector_harness,
        research_mode=research_mode,
        enforce_expected_status=False,
    )
    combined_report = evaluate_candidates(items, embed_once, harness, research_mode=research_mode)

    vec_obs = {row["item_id"]: row for row in vector_report["observations"]}
    comb_obs = {row["item_id"]: row for row in combined_report["observations"]}
    vec_cases = {row["item_id"]: row for row in vector_report["candidate_cases_for_human_review"]}
    comb_cases = {
        row["item_id"]: row for row in combined_report["candidate_cases_for_human_review"]
    }

    per_item: list[dict[str, Any]] = []
    added_evidence_total = 0
    top1_changed_count = 0
    vec_failed = {row["item_id"] for row in vector_report["mechanical_failures"]}
    comb_failed = {row["item_id"] for row in combined_report["mechanical_failures"]}
    for item in items:
        item_id = item["id"]
        v_ids = list(vec_obs.get(item_id, {}).get("evidence_ids") or [])
        c_ids = list(comb_obs.get(item_id, {}).get("evidence_ids") or [])
        # A one-sided failure is not evidence that the surviving arm contributed
        # anything. Keep it visible as an incomplete comparison instead of
        # treating the failed arm like a successful empty retrieval.
        comparable = (
            item_id in vec_obs
            and item_id in comb_obs
            and item_id not in vec_failed
            and item_id not in comb_failed
        )
        added = [eid for eid in c_ids if eid not in v_ids] if comparable else []
        added_evidence_total += len(added)
        v_top = (vec_cases.get(item_id) or {}).get("top_evidence_id", "")
        c_top = (comb_cases.get(item_id) or {}).get("top_evidence_id", "")
        if comparable and v_top != c_top:
            top1_changed_count += 1
        per_item.append(
            {
                "item_id": item_id,
                "comparison_status": "comparable" if comparable else "incomplete",
                "vector_only_status": (vec_cases.get(item_id) or {}).get("status", "error"),
                "combined_status": (comb_cases.get(item_id) or {}).get("status", "error"),
                "vector_only_count": len(v_ids),
                "combined_count": len(c_ids),
                "added_evidence_ids": added,
                "top1_changed": comparable and v_top != c_top,
            }
        )

    return {
        "combined_report": combined_report,
        "vector_only_observations": vector_report["observations"],
        "summary": {
            "total_cases": len(items),
            "comparable_cases": sum(row["comparison_status"] == "comparable" for row in per_item),
            "vector_only_answered": sum(
                1 for row in vec_cases.values() if row.get("status") == "answered"
            ),
            "combined_answered": sum(
                1 for row in comb_cases.values() if row.get("status") == "answered"
            ),
            "graph_added_evidence_count": added_evidence_total,
            "top1_changed_count": top1_changed_count,
            "vector_only_mechanical_passed": vector_report["mechanical_passed"],
            "combined_mechanical_passed": combined_report["mechanical_passed"],
        },
        "per_item": per_item,
    }
