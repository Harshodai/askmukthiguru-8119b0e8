"""Tests for Task 6: Section 14 ablation metrics and Section 21.5 cross-system invalidation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def test_compute_ablation_metrics_computes_ir_metrics_and_abstention_accuracy():
    from evaluation.governed_retrieval import compute_ablation_metrics

    items = [
        {
            "id": "q1",
            "query": "What is stillness?",
            "relevance_grades": {"ev-1": 3, "ev-2": 1},
            "expect_abstain": False,
        },
        {
            "id": "q2",
            "query": "Write Python code",
            "relevance_grades": {},
            "expect_abstain": True,
        },
    ]
    report = {
        "human_labeled_quality_status": "UNVERIFIED",
        "observations": [
            {
                "item_id": "q1",
                "latency_ms": 12.0,
                "evidence_ids": ["ev-1", "ev-3"],
                "source_ids": ["src-1", "src-2"],
                "teacher_ids": ["preethaji", "krishnaji"],
            },
            {
                "item_id": "q2",
                "latency_ms": 4.0,
                "evidence_ids": [],
                "source_ids": [],
                "teacher_ids": [],
            },
        ],
        "candidate_cases_for_human_review": [
            {"item_id": "q1", "status": "answered"},
            {"item_id": "q2", "status": "abstained"},
        ],
    }
    metrics = compute_ablation_metrics(report, items, k=5)
    assert metrics["human_labeled_quality_status"] == "UNVERIFIED"
    assert metrics["recall_at_k"] == 0.5  # 1 of 2 relevant docs for q1
    assert metrics["precision_at_k"] == 0.5  # 1 of 2 retrieved docs for q1
    assert metrics["mrr"] == 1.0
    assert metrics["ndcg_at_k"] > 0.7
    assert metrics["abstention_accuracy"] == 1.0
    assert metrics["duplicate_rate"] == 0.0
    assert metrics["source_diversity"] == 2
    assert metrics["teacher_diversity"] == 2
    assert "provenance" in metrics


def test_evaluate_vector_vs_graph_ablation_includes_semantic_concepts_off_arm():
    from domain.evidence_contract import EvidenceCandidate
    from evaluation.governed_retrieval import evaluate_vector_vs_graph_ablation
    from services.semantic_understanding import SemanticUnderstandingEngine
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    cand = EvidenceCandidate(
        evidence_id="ev-1",
        source_id="src-1",
        source_url="https://example.org/v1",
        source_version="v1",
        teacher_id="preethaji",
        speaker_verified=True,
        text="Stillness dissolves suffering.",
        content_hash="h1",
        retrieval_source="qdrant",
        rights_status="licensed",
    )
    engine = SemanticUnderstandingEngine(embed_fn=lambda texts: [[1.0, 0.0] for _ in texts])
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=SimpleNamespace(search=lambda **_kw: [cand]),
        resolve_candidates=lambda ids: {"ev-1": cand} if "ev-1" in ids else {},
        semantic_engine=engine,
        config=HarnessConfig(graph_enabled=False, okf_enabled=False),
    )
    items = [
        {
            "id": "q1",
            "query": "What is stillness?",
            "expected_status": "answered",
            "relevance_grades": {"ev-1": 3},
        },
    ]
    out = evaluate_vector_vs_graph_ablation(
        items, lambda _q: [1.0, 0.0], harness, include_semantic_off_arm=True
    )
    assert "semantic_concepts_off" in out["arm_reports"]
    assert "metrics" in out
    assert "semantic_concepts_off" in out["metrics"]
    assert out["human_labeled_quality_status"] == "UNVERIFIED"


@pytest.mark.asyncio
async def test_ontology_version_bump_rekeys_pipeline_coordinator_cache(monkeypatch):
    from app.config import settings
    from app.pipeline.pipeline_coordinator import PipelineCoordinator

    coord = PipelineCoordinator(MagicMock())
    monkeypatch.setattr(settings, "ontology_version", "v1")
    key_v1 = coord._build_context_aware_cache_key("What is stillness?", "en")
    monkeypatch.setattr(settings, "ontology_version", "v2")
    key_v2 = coord._build_context_aware_cache_key("What is stillness?", "en")
    assert key_v1 != key_v2
    assert ":ont:v1:" in key_v1
    assert ":ont:v2:" in key_v2


@pytest.mark.asyncio
async def test_revoked_source_blocked_across_hot_exact_and_queued_sse(monkeypatch):
    import services.chat_evidence as chat_evidence
    from app.config import settings
    from app.pipeline.stages.cache_stage import CacheCheckStage, hot_cache
    from app.pipeline.stages.context import PipelineContext

    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    hot_cache.clear()
    citation = {
        "evidence_id": "ev-revoked",
        "source_id": "src-1",
        "source_version": "v1",
        "content_hash": "h1",
        "teacher_id": "preethaji",
        "speaker_verified": True,
        "source_url": "https://example.org/watch?v=1",
    }

    async def revoked_resolve(_ids, **_kw):
        return {}

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", revoked_resolve)

    # 1. Queued SSE evidence check refuses revoked citation
    assert (
        await chat_evidence.queued_evidence_current(
            {"citations": [citation], "intent": "QUERY"},
            {"id": "u1", "tenant_id": "oneness", "corpus_id": "askmukthiguru"},
        )
        is False
    )

    # 2. Hot cache hit is discarded when citations_current returns False
    hot_cache.put("k-revoked", "Old answer", [citation], ttl=60.0, intent="QUERY")
    ctx = PipelineContext(
        container=SimpleNamespace(
            exact_cache=SimpleNamespace(get=lambda *_a, **_kw: None),
            semantic_cache=None,
        ),
        coordinator=MagicMock(),
        request=SimpleNamespace(),
        user_msg="What is stillness?",
        preferred_lang="en",
        cache_key="k-revoked",
        query_for_embedding="What is stillness?",
        user_id="u1",
    )
    assert await CacheCheckStage().run(ctx) is None
