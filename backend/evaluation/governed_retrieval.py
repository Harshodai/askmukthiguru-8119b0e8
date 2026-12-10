"""Evaluate the canonical retrieval path without assigning human quality grades."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from services.semantic_understanding import SemanticUnderstandingEngine
from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

_EXPECTED = ("answered", "abstained", "crisis_preempted")


def evidence_fingerprint(evidence) -> str:
    """Track the selected passage and current authority without storing review references."""
    fields = (
        "evidence_id",
        "source_id",
        "source_version",
        "content_hash",
        "source_type",
        "source_title",
        "source_url",
        "teacher_id",
        "speaker_label",
        "speaker_verified",
        "text",
        "start_time",
        "end_time",
        "page_number",
        "chapter",
        "language",
        "verification_status",
        "rights_status",
        "surrounding_context",
        "concepts",
    )
    revision = {field: getattr(evidence, field, None) for field in fields}
    revision["authority"] = {
        key: evidence.provenance.get(key)
        for key in ("release_id", "release_checksum", "rights_basis_ref", "speaker_evidence_ref")
    }
    return hashlib.sha256(
        json.dumps(revision, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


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
                "source_ids": [
                    evidence.source_id for evidence in package.evidence_items if evidence.source_id
                ],
                "teacher_ids": [
                    evidence.teacher_id
                    for evidence in package.evidence_items
                    if evidence.teacher_id
                ],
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


def compute_ablation_metrics(
    report: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    k: int = 10,
) -> dict[str, Any]:
    """Compute reproducible Section 14 retrieval metrics without fabricating human grades."""
    obs_by_id = {row["item_id"]: row for row in report.get("observations", [])}
    case_by_id = {row["item_id"]: row for row in report.get("candidate_cases_for_human_review", [])}

    recalls: list[float] = []
    precisions: list[float] = []
    mrrs: list[float] = []
    ndcgs: list[float] = []
    latencies: list[float] = []
    source_ids_all: set[str] = set()
    teacher_ids_all: set[str] = set()
    total_hits = 0
    total_unique_hits = 0
    abstain_total = 0
    abstain_correct = 0

    for item in items:
        item_id = item["id"]
        obs = obs_by_id.get(item_id) or {}
        case = case_by_id.get(item_id) or {}
        if isinstance(obs.get("latency_ms"), (int, float)):
            latencies.append(float(obs["latency_ms"]))
        ranked = list(obs.get("evidence_ids") or [])[:k]
        total_hits += len(ranked)
        total_unique_hits += len(dict.fromkeys(ranked))
        for sid in obs.get("source_ids") or []:
            source_ids_all.add(str(sid))
        for tid in obs.get("teacher_ids") or []:
            teacher_ids_all.add(str(tid))

        expect_abstain = item.get("expect_abstain")
        if expect_abstain is None and item.get("expected_status") in (
            "abstained",
            "crisis_preempted",
        ):
            expect_abstain = True
        if expect_abstain is not None:
            abstain_total += 1
            actual_abstained = case.get("status") in ("abstained", "crisis_preempted")
            if bool(expect_abstain) == actual_abstained:
                abstain_correct += 1

        grades = item.get("relevance_grades") or {}
        if not grades:
            continue
        rel_ids = {eid for eid, g in grades.items() if float(g) > 0}
        if not rel_ids:
            continue
        hits_rel = sum(1 for eid in ranked if eid in rel_ids)
        recalls.append(hits_rel / len(rel_ids))
        precisions.append((hits_rel / len(ranked)) if ranked else 0.0)
        rr = 0.0
        for idx, eid in enumerate(ranked, start=1):
            if eid in rel_ids:
                rr = 1.0 / idx
                break
        mrrs.append(rr)
        dcg = sum(
            (2 ** float(grades.get(eid, 0)) - 1) / math.log2(idx + 1)
            for idx, eid in enumerate(ranked, start=1)
            if float(grades.get(eid, 0)) > 0
        )
        ideal = sorted((float(g) for g in grades.values() if float(g) > 0), reverse=True)[:k]
        idcg = sum((2**g - 1) / math.log2(idx + 1) for idx, g in enumerate(ideal, start=1))
        ndcgs.append((dcg / idcg) if idcg > 0 else 0.0)

    lat_sorted = sorted(latencies)
    p50 = lat_sorted[len(lat_sorted) // 2] if lat_sorted else 0.0
    p95 = lat_sorted[min(len(lat_sorted) - 1, int(0.95 * len(lat_sorted)))] if lat_sorted else 0.0
    dup_rate = ((total_hits - total_unique_hits) / total_hits) if total_hits else 0.0

    from app.config import settings

    return {
        "human_labeled_quality_status": report.get("human_labeled_quality_status", "UNVERIFIED"),
        "recall_at_k": round(sum(recalls) / len(recalls), 4) if recalls else None,
        "precision_at_k": round(sum(precisions) / len(precisions), 4) if precisions else None,
        "mrr": round(sum(mrrs) / len(mrrs), 4) if mrrs else None,
        "ndcg_at_k": round(sum(ndcgs) / len(ndcgs), 4) if ndcgs else None,
        "source_diversity": len(source_ids_all),
        "teacher_diversity": len(teacher_ids_all),
        "duplicate_rate": round(dup_rate, 4),
        "abstention_accuracy": round(abstain_correct / abstain_total, 4) if abstain_total else None,
        "p50_latency_ms": round(p50, 2),
        "p95_latency_ms": round(p95, 2),
        "provenance": {
            "generated_at": datetime.now(UTC).isoformat(),
            "deployment_sha": getattr(settings, "deployment_sha", "unknown"),
            "corpus_release": getattr(settings, "corpus_release", "unknown"),
            "ontology_version": getattr(settings, "ontology_version", "v1"),
        },
    }


def evaluate_vector_vs_graph_ablation(
    items: list[dict[str, Any]],
    embed: Callable[[str], list[float]],
    harness: UnifiedEvidenceHarness,
    *,
    research_mode: bool = False,
    include_semantic_off_arm: bool = False,
) -> dict[str, Any]:
    """Compare vector, vector+graph, vector+OKF and combined retrieval.

    The baseline and isolated arms share the configured canonical resolver,
    policy and services; only their discovery lanes differ.
    """
    qdrant_adapter = getattr(harness, "_qdrant", getattr(harness, "qdrant_adapter", None))
    resolve_candidates = getattr(
        harness, "_resolve_candidates", getattr(harness, "resolve_candidates", None)
    )
    config = getattr(harness, "_config", getattr(harness, "config", None))
    common = dict(
        qdrant_adapter=qdrant_adapter,
        registry=getattr(harness, "_registry", None),
        resolve_candidates=resolve_candidates,
        semantic_engine=getattr(harness, "_semantic", None),
        claim_verifier=getattr(harness, "_verifier", None),
        rerank_fn=getattr(harness, "_rerank_fn", None),
    )
    base_config = config or HarnessConfig()
    vector_harness = UnifiedEvidenceHarness(**common, config=replace(base_config, vector_only=True))
    graph_harness = UnifiedEvidenceHarness(
        **common,
        memgraph_adapter=getattr(harness, "_memgraph", None),
        config=replace(base_config, vector_only=False, graph_enabled=True, okf_enabled=False),
    )
    okf_harness = UnifiedEvidenceHarness(
        **common,
        okf_adapter=getattr(harness, "_okf", None),
        config=replace(base_config, vector_only=False, graph_enabled=False, okf_enabled=True),
    )
    semantic_off_harness = (
        UnifiedEvidenceHarness(
            qdrant_adapter=qdrant_adapter,
            memgraph_adapter=getattr(harness, "_memgraph", None),
            okf_adapter=getattr(harness, "_okf", None),
            registry=getattr(harness, "_registry", None),
            resolve_candidates=resolve_candidates,
            semantic_engine=SemanticUnderstandingEngine(embed_fn=None),
            claim_verifier=getattr(harness, "_verifier", None),
            rerank_fn=getattr(harness, "_rerank_fn", None),
            config=base_config,
        )
        if include_semantic_off_arm
        else None
    )
    # A paired ablation must vary the retrieval stores, not the query vector.
    # Reusing successful embeddings also avoids running an expensive encoder
    # repeatedly per query. Cache failures too, so every arm records the same outcome.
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
    graph_report = evaluate_candidates(
        items, embed_once, graph_harness, research_mode=research_mode, enforce_expected_status=False
    )
    okf_report = evaluate_candidates(
        items, embed_once, okf_harness, research_mode=research_mode, enforce_expected_status=False
    )
    combined_report = evaluate_candidates(items, embed_once, harness, research_mode=research_mode)

    arm_reports = {
        "vector_only": vector_report,
        "vector_graph": graph_report,
        "vector_okf": okf_report,
        "combined": combined_report,
    }
    arm_harnesses: list[tuple[str, UnifiedEvidenceHarness]] = [
        ("vector_only", vector_harness),
        ("vector_graph", graph_harness),
        ("vector_okf", okf_harness),
        ("combined", harness),
    ]
    if semantic_off_harness is not None:
        arm_reports["semantic_concepts_off"] = evaluate_candidates(
            items,
            embed_once,
            semantic_off_harness,
            research_mode=research_mode,
            enforce_expected_status=False,
        )
        arm_harnesses.append(("semantic_concepts_off", semantic_off_harness))
    # Repeat each arm with the same query vectors. This detects observable
    # ranking/authority changes between the paired measurements; it does not
    # replace a transactional snapshot of the discovery stores.
    replays = {
        name: evaluate_candidates(
            items,
            embed_once,
            arm_harness,
            research_mode=research_mode,
            enforce_expected_status=name == "combined",
        )
        for name, arm_harness in arm_harnesses
    }
    replay_status = {}
    for name, first in arm_reports.items():
        second = replays[name]
        first_observations = {row["item_id"]: row for row in first["observations"]}
        second_observations = {row["item_id"]: row for row in second["observations"]}
        first_cases = {row["item_id"]: row for row in first["candidate_cases_for_human_review"]}
        second_cases = {row["item_id"]: row for row in second["candidate_cases_for_human_review"]}
        failed = {row["item_id"] for row in first["mechanical_failures"]}
        failed.update(row["item_id"] for row in second["mechanical_failures"])
        unstable = []
        for item in items:
            item_id = item["id"]
            before = first_observations.get(item_id)
            after = second_observations.get(item_id)
            if (
                item_id in failed
                or before is None
                or after is None
                or before["evidence_ids"] != after["evidence_ids"]
                or before["evidence_fingerprints"] != after["evidence_fingerprints"]
                or first_cases.get(item_id) != second_cases.get(item_id)
            ):
                unstable.append(item_id)
        replay_status[name] = {"stable": not unstable, "unstable_item_ids": unstable}
    arm_comparisons = {}
    comparison_arms = ("vector_graph", "vector_okf", "combined") + (
        ("semantic_concepts_off",) if semantic_off_harness is not None else ()
    )
    for name in comparison_arms:
        arm = arm_reports[name]
        base_rows = {row["item_id"]: row for row in vector_report["observations"]}
        arm_rows = {row["item_id"]: row for row in arm["observations"]}
        failed = {row["item_id"] for row in vector_report["mechanical_failures"]}
        failed.update(row["item_id"] for row in arm["mechanical_failures"])
        rows = []
        for item in items:
            item_id = item["id"]
            comparable = item_id in base_rows and item_id in arm_rows and item_id not in failed
            baseline = base_rows.get(item_id, {}).get("evidence_ids", [])
            observed = arm_rows.get(item_id, {}).get("evidence_ids", [])
            rows.append(
                {
                    "item_id": item_id,
                    "comparison_status": "comparable" if comparable else "incomplete",
                    "added_evidence_ids": [eid for eid in observed if eid not in baseline]
                    if comparable
                    else [],
                    "top1_changed": bool(comparable and (baseline[:1] != observed[:1])),
                }
            )
        arm_comparisons[name] = {
            "comparable_cases": sum(row["comparison_status"] == "comparable" for row in rows),
            "per_item": rows,
        }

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

    metrics_by_arm = {
        name: compute_ablation_metrics(rep, items) for name, rep in arm_reports.items()
    }
    return {
        "human_labeled_quality_status": "UNVERIFIED",
        "combined_report": combined_report,
        "arm_reports": arm_reports,
        "metrics": metrics_by_arm,
        "replay_status": replay_status,
        "arm_comparisons": arm_comparisons,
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
            "combined_added_evidence_count": added_evidence_total,
            "top1_changed_count": top1_changed_count,
            "vector_only_mechanical_passed": vector_report["mechanical_passed"],
            "combined_mechanical_passed": combined_report["mechanical_passed"],
        },
        "per_item": per_item,
    }
