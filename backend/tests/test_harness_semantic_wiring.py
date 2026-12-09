"""Tests for Task 2: wiring SemanticUnderstandingEngine and cached prototypes into harnesses."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def test_build_governed_evidence_harness_wires_embed_fn_and_caches_prototypes():
    from services.unified_evidence_harness import build_governed_evidence_harness

    calls: list[list[str]] = []

    def fake_encode(texts: list[str]) -> list[list[float]]:
        calls.append(list(texts))
        out = []
        for t in texts:
            low = t.lower()
            if "soul sync" in low or "practice" in low:
                out.append([0.0, 1.0, 0.0])
            else:
                out.append([1.0, 0.0, 0.0])
        return out

    h1 = build_governed_evidence_harness(
        qdrant_client=None,
        memgraph_driver=None,
        collection="gov_col",
        tenant_id="oneness",
        corpus_id="askmukthiguru",
        embed_fn=fake_encode,
    )
    interp1 = h1._semantic.interpret("What is the beautiful state?")
    assert interp1.method == "embedding_semantic"
    assert len(calls) == 2  # 1 batch for prototypes + 1 for query

    h2 = build_governed_evidence_harness(
        qdrant_client=None,
        memgraph_driver=None,
        collection="gov_col",
        tenant_id="oneness",
        corpus_id="askmukthiguru",
        embed_fn=fake_encode,
    )
    assert h1._semantic is h2._semantic
    interp2 = h2._semantic.interpret("How do I practice Soul Sync?")
    assert interp2.method == "embedding_semantic"
    assert interp2.intent == "practice_howto"
    assert len(calls) == 3  # prototypes reused; only 1 new query encode


def test_semantic_engine_embed_failure_degrades_safely_to_lexical_fallback():
    from services.semantic_understanding import SemanticUnderstandingEngine

    def broken_encode(_texts: list[str]) -> list[list[float]]:
        raise RuntimeError("onnx unavailable")

    engine = SemanticUnderstandingEngine(embed_fn=broken_encode)
    interp = engine.interpret("Compare Sri Preethaji and Sri Krishnaji on suffering")
    assert interp.method == "lexical_fallback"
    assert interp.intent == "comparative_teachers"


def test_harness_retrieve_and_verify_reuses_precomputed_query_dense():
    from services.semantic_understanding import SemanticUnderstandingEngine
    from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

    encode_calls: list[list[str]] = []

    def fake_encode(texts: list[str]) -> list[list[float]]:
        encode_calls.append(list(texts))
        return [[1.0, 0.0, 0.0] for _ in texts]

    engine = SemanticUnderstandingEngine(embed_fn=fake_encode)
    harness = UnifiedEvidenceHarness(
        qdrant_adapter=None,
        semantic_engine=engine,
        config=HarnessConfig(qdrant_configured=False, graph_enabled=False, okf_enabled=False),
    )
    pkg = harness.retrieve_and_verify(
        query="What is the beautiful state?",
        query_dense=[1.0, 0.0, 0.0],
    )
    # 1 prototype batch encode only; query_dense reused without re-encoding query text
    assert len(encode_calls) == 1
    assert any(t == "semantic_method:embedding_semantic" for t in pkg.trace)


@pytest.mark.asyncio
async def test_retrieve_teaching_documents_passes_container_embed_fn(monkeypatch):
    import services.chat_evidence as chat_evidence
    import services.unified_evidence_harness as harness_module

    captured: dict[str, object] = {}

    class FakeEmbedding:
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0, 0.0] for _ in texts]

        async def encode_single_full_async(self, _q: str) -> dict:
            return {"dense": [1.0, 0.0, 0.0], "sparse": {}}

    fake_container = SimpleNamespace(
        embedding=FakeEmbedding(),
        qdrant_client=None,
        memgraph_driver=None,
    )
    monkeypatch.setattr("app.dependencies.get_container", lambda: fake_container)
    monkeypatch.setattr(
        "services.evidence_adapters.qdrant_projection.governed_collection_name",
        lambda: "gov_col",
    )
    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", lambda *a, **kw: {})

    orig_builder = harness_module.build_governed_evidence_harness

    def spy_builder(**kwargs):
        captured.update(kwargs)
        return orig_builder(**kwargs)

    monkeypatch.setattr(harness_module, "build_governed_evidence_harness", spy_builder)

    scope = SimpleNamespace(tenant_id="oneness", corpus_id="askmukthiguru", teacher_id=None)
    _docs, _trace = await chat_evidence.retrieve_teaching_documents(
        "What is the beautiful state?",
        scope,
        [],
        budget_s=2.0,
    )
    assert captured.get("embed_fn") == fake_container.embedding.encode
